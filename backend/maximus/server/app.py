"""Loopback IPC surface.

Auth model (ADR-009): the long-lived token is presented once over an HTTP header, and
the WebSocket is opened with a single-use, short-lived ticket. A ticket in a URL is
therefore useless after ~10 seconds and cannot be replayed, while the real secret never
appears in a URL that might be logged.

Cross-origin policy (ADR-014): the UI's origin is never the backend's, so the ticket
exchange needs an explicit allowlist — see ``cors.py``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets as _secrets
import shutil
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import anyio
from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .. import __version__, about, helppages, ospick
from ..agent.runtime import DEFAULT_HISTORY_LIMIT, CancelBy, TurnRuntime
from ..answer_pictures import mime_of
from ..browser import BrowserSession
from ..browser.discovery import (
    BROWSER_SERVER,
    CLI_PACKAGE,
    MCP_PACKAGE,
    BrowserRuntime,
    refresh_runtime,
)
from ..config import PermissionsConfig
from ..delegation.service import DelegationService
from ..dream import DreamScheduler
from ..events import (
    PROTOCOL_VERSION,
    AboutReport,
    AboutState,
    AnyCommand,
    ApprovalDecided,
    ApprovalSurface,
    AttachmentUpload,
    CommandFailed,
    ConversationLoaded,
    ConversationStarted,
    ConversationTranscript,
    DocumentsSurface,
    DreamSurface,
    HelpOpened,
    HelpRefused,
    HistoryConversation,
    HistoryLoadCommand,
    HistorySurface,
    JobSurface,
    McpCatalog,
    McpCatalogEnv,
    McpCatalogHit,
    McpGrantToolCommand,
    McpInstallBundleCommand,
    McpRejected,
    McpSearchCommand,
    McpSetClassifyCommand,
    McpSetDismissedCommand,
    McpSetEnabledCommand,
    McpSetHeadCommand,
    McpSetLimitsCommand,
    McpSetToolEnabledCommand,
    McpSurface,
    McpUpdate,
    McpUpdateCommand,
    MemorySurface,
    PictureSaveCommand,
    PictureSaved,
    QueueSurface,
    RagTested,
    SecurityGatedCall,
    SecurityGrantEvent,
    SecurityListCommand,
    SecurityRepeatStop,
    SecuritySurface,
    SessionGap,
    SessionHello,
    SettingsRejected,
    SettingsRestarting,
    SettingsUpdated,
    SkillsRejected,
    VoiceStateUpdated,
    build_event,
    command_rejection,
    parse_command,
)
from ..jobs.queue import QueueEngine
from ..jobs.scheduler import JobScheduler
from ..llm.provider import LLMProvider
from ..llm.types import Message
from ..mcp.bundles import MAX_BUNDLE_BYTES, fetch_bundle, install_bundle, retire_bundle_trees
from ..mcp.catalog import CatalogResult, RegistryCatalog
from ..mcp.client import MAX_RESULT_IMAGE_BYTES
from ..mcp.discovery import ServerSpec
from ..mcp.grant import (
    ALLOW_PATH,
    CLASSIFY_PATH,
    CONFIRM_PATH,
    DENY_PATH,
    REGISTER_PATH,
    allow_entry,
    matching_rule,
    merge,
    register_entry,
)
from ..mcp.lifecycle import BrowserRelauncher, ServerController
from ..mcp.limits import ServerLimits
from ..mcp.own import McpServerStore, McpStoreError, OwnServer
from ..mcp.stack import ToolStack
from ..mcp.update import (
    UPDATED,
    BrowserRow,
    InstalledPackage,
    update_browser,
    update_server,
)
from ..permissions.approvals import ApprovalLedger, Decision

# ADR-196: the settings probe dials the database with this module's own ladder. It lives here at
# module scope, not behind the rag extra, because ``rag/qdrant.py`` is pure ``httpx`` over the
# core dependency plus stdlib — the extra gates the *embedder*, never this REST dialect.
from ..rag.qdrant import probe_connection
from ..settings import ChangeReport, SettingsError, SettingsService, mask_secrets
from ..shell.service import ShellService
from ..skills.service import SkillsService
from ..store import AttachmentRejected, ConversationStore, MemoryStore, SecurityStore
from ..store.dream import OPEN_STATUSES, Proposal
from ..voice.pipeline import VoicePipeline
from .bus import EventBus
from .cors import LoopbackCORSMiddleware

if TYPE_CHECKING:
    # Type-only on purpose (ADR-162): all this module needs at runtime is the object the
    # composition root hands it. Importing ``rag.service`` for real would pull the whole
    # retrieval package — the index job, the extractors, the spawn guard — into every process
    # that serves a socket, tests included; whether to pay for those modules is the composition
    # root's decision, made once per launch and gated on the ``documents`` capability. The one
    # measured weight in that chain, ``pypdf`` at **240.7 ms** here, no longer rides it:
    # ``extract.py`` imports it inside ``_pdf_text``, where a PDF is actually parsed.
    from ..rag.scheduler import DocumentsScheduler
    from ..rag.service import DocumentsService

log = logging.getLogger("maximus.server")

_TICKET_TTL_S = 10.0
_TICKET_CAPACITY = 128

# Which process is answering used to be a constant drawn here. It is the bus's own ``launch_id``
# now (ADR-130), because the fact it states is about the sequence of ``seq`` numbers that bus
# counts — and a page cannot tell "the socket reconnected" from "the process behind it was
# replaced" by looking at ``backend_version``, since the shell relaunches the *same build*. Keeping
# the state on a wrong guess leaves a caret streaming over an answer nobody is producing; dropping
# it on a wrong guess throws away approval cards the person still has to answer.

#: When this process started, read once at import. The About panel's "running since", and the only
#: date a development run can state without a qualifier — the newest commit's date describes the
#: files, not the process that is answering, and a bundle's stamp describes the build, not this run.
#: Taken at import rather than passed in because nothing else in this process knows when it began.
LAUNCHED_AT = datetime.now().astimezone()


class _TicketStore:
    """Single-use, expiring tickets. Bounded so a hostile client cannot grow it."""

    def __init__(self, ttl_s: float = _TICKET_TTL_S, capacity: int = _TICKET_CAPACITY) -> None:
        self._ttl = ttl_s
        self._capacity = capacity
        self._tickets: OrderedDict[str, float] = OrderedDict()

    def issue(self) -> str:
        now = time.monotonic()
        while self._tickets and next(iter(self._tickets.values())) < now:
            self._tickets.popitem(last=False)
        if len(self._tickets) >= self._capacity:
            self._tickets.popitem(last=False)
        ticket = _secrets.token_urlsafe(32)
        self._tickets[ticket] = now + self._ttl
        return ticket

    def consume(self, ticket: str) -> bool:
        expiry = self._tickets.pop(ticket, None)
        return expiry is not None and expiry > time.monotonic()


def create_app(
    *,
    runtime: TurnRuntime,
    bus: EventBus,
    provider: LLMProvider,
    token: str,
    capabilities: tuple[str, ...] = (),
    allowed_origins: Sequence[str] = (),
    load_transcript: Callable[[], ConversationTranscript] | None = None,
    settings: SettingsService | None = None,
    voice: VoicePipeline | None = None,
    tools: ToolStack | None = None,
    memory: MemoryStore | None = None,
    dream: DreamScheduler | None = None,
    jobs: JobScheduler | None = None,
    #: The conversation queue's engine (ADR-202). Optional the way the scheduler is: a build
    #: whose database could not be opened has no queue rows to pump, and its ``queue.*``
    #: commands are answered with that fact rather than ignored.
    queue: QueueEngine | None = None,
    skills: SkillsService | None = None,
    shell: ShellService | None = None,
    conversations: ConversationStore | None = None,
    #: Where the history panel's markdown exports are written. Its own parameter rather than a field
    #: read off the store, because the store is about rows and this is about a directory on disk —
    #: and a build handed a store but no directory refuses an export and says so, rather than
    #: inventing a location the person would have to go and find.
    exports_dir: Path | None = None,
    browser: BrowserSession | None = None,
    mcp: ServerController | None = None,
    mcp_store: McpServerStore | None = None,
    #: Paints the server panel, given what just happened to it: ``"live"``, ``"restart"`` or
    #: ``""`` for "nothing changed, this is the state". See ``McpSurface.applied``.
    mcp_surface: Callable[[str], McpSurface] | None = None,
    #: The one seam through which the public MCP registry is asked anything (ADR-082). Optional
    #: because a build can be started without outbound registry access; the panel then draws no
    #: search box, and a search that arrives anyway is answered with that fact rather than ignored.
    mcp_catalog: RegistryCatalog | None = None,
    #: Where installed MCP Bundles are unpacked (ADR-154). Optional the same way the exports
    #: directory is: a build handed no directory refuses a bundle and says so, rather than
    #: inventing a location the person would have to go and find. It is not a configuration knob —
    #: see ``config.py``'s ``mcp_bundles_dir`` for why a bundle tree is code, not a setting.
    mcp_bundles_dir: Path | None = None,
    #: The delegated worker this process resolved, if any (ADR-028). Optional because off is the
    #: shipped default: a build with no delegation layer sends no ``delegation`` field at all,
    #: which is a different sentence from one that resolved nothing and says why.
    delegation: DelegationService | None = None,
    #: The document index this build can walk (ADR-162). Optional the way the layers above are:
    #: a build with no store, or no ``[rag]`` extra, passes no service, sends no
    #: ``documents`` field on the hello, and the UI draws no chip — the capability is the
    #: difference between "off" and "cannot be on here".
    documents: DocumentsService | None = None,
    #: The night clock over that service (ADR-165). Handed to the lifespan only to be armed and
    #: stopped: the clock publishes nothing of its own — it reaches the window through the
    #: service's ``documents.state`` frame — so this parameter is a lifecycle handle, not a
    #: source of frames.
    documents_clock: DocumentsScheduler | None = None,
    #: The grant journal this build can read (ADR-194). Optional the way the conversation
    #: store is: a process whose database could not be opened has no journal, and a
    #: ``security.list`` that arrives anyway is answered with that fact rather than ignored —
    #: the composition root also leaves the ``security`` capability out in that case, so the
    #: chip is only drawn where the answer would not be a refusal.
    security: SecurityStore | None = None,
) -> FastAPI:
    if len(token) < 32:
        raise ValueError("IPC token must be at least 32 characters")
    if mcp is not None and mcp_store is None:
        # A server the socket could start and no file to record it in: the change would be live
        # for this run and gone on the next launch, with nothing on the wire saying so.
        raise ValueError("an MCP owner needs the store that owns the definitions")

    tickets = _TicketStore()
    bearer = HTTPBearer(auto_error=False)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await runtime.start()
        try:
            # Only opens the microphone if the configuration asked for it at launch; the
            # probe that decides whether voice exists at all already ran, before the app was
            # built, so nothing here is discovering the machine on a client's first request.
            if voice is not None:
                await voice.start()
            # Tool servers start here rather than in the launcher because the loop they need
            # does not exist until the server is running — and because a fresh socket's
            # ``session.hello`` must already know what was refused and why.
            # When there is an owner (ADR-036) the start goes *through* it, so the task that
            # enters these sessions is the one task that can exit them — which is what makes a
            # later one-server restart, or a server added from the panel, possible at all.
            if mcp is not None:
                await mcp.start()
            elif tools is not None:
                await tools.start()
            # The dream clock arms here for the same reason: it needs this event loop, and a
            # job started before the socket surface exists could not be cancelled by anyone.
            # Starting it also closes the job rows a killed process left behind, so the first
            # ``session.hello`` already tells the truth about what is running.
            if dream is not None:
                await dream.start()
            # The job clock arms here for the same two reasons the dream clock does: it needs
            # this event loop, and a run that started before the socket surface existed could not
            # be cancelled by anyone. Starting it also closes the run rows a killed process left
            # behind, so the first ``session.hello`` already tells the truth about what ran.
            if jobs is not None:
                await jobs.start()
            # The queue engine arms here too (ADR-202): parking the workers an earlier process
            # died holding is a database read, and re-running them takes this event loop — and
            # a worker that started before the socket surface existed could not be cancelled by
            # anyone. Its first paint is the hello frame below, which already carries the rows.
            if queue is not None:
                await queue.start()
            # The night clock arms here too, for the same two reasons the other clocks give: it
            # needs this event loop, and its ``session.hello`` painting must answer "when will
            # this re-index run?" from the state of a clock that has already looked for a missed
            # night. Starting it never starts a walk — ``[documents].enabled`` was read at
            # launch and a fire only ever goes through the service's own single-flight door.
            if documents_clock is not None:
                await documents_clock.start()
            yield
        finally:
            # The clocks first, and jobs before dream: a run mid-model-call holds the
            # provider the runtime is about to close, and stopping the clock is what turns
            # "the backend stopped while this run was in flight" into a written row instead of
            # an orphan the next launch has to guess about. The documents clock goes ahead of
            # both — stopping it ends only that clock, never a walk in flight (ADR-165's
            # decision), so there is nothing in its way and nothing in its way below.
            if documents_clock is not None:
                await documents_clock.stop()
            if jobs is not None:
                await jobs.stop()
            # The queue engine next, right behind its clock: stopping it refuses any *new*
            # worker while the runtime below still has to settle the ones already running, and
            # their records still reach the engine's sink on the way down (ADR-202).
            if queue is not None:
                await queue.stop()
            if dream is not None:
                await dream.stop()
            # Approvals next: a turn parked on a card nobody will answer must be released
            # before anything else is torn down, or shutdown waits on a future forever.
            if tools is not None:
                tools.approvals.cancel_all()
                # "For this session" means this process. Clearing here is what makes that true
                # for the rarer case too — a backend restarted inside a process that is still
                # running — where the ledger object would otherwise outlive the session it
                # described and carry its permissions into the next one.
                tools.approvals.clear_grants()
            # Voice next: it holds a capture device and a synthesis process, and both should
            # be released before the conversation runtime goes away.
            if voice is not None:
                await voice.shutdown()
            # The shell, before the runtime that started it. `runtime.stop()` states in its own
            # docstring that a command running on a worker thread is not part of it — which is why
            # the three turn-level paths call `stop_running` themselves — and nothing else in this
            # order does either. Closing the window over a command in flight therefore left the
            # whole process tree running with nobody responsible for it and no timeout budget left
            # to stop it, which is the case the tree kill in `shell/service.py` exists to prevent.
            if shell is not None:
                stopped = await asyncio.to_thread(shell.stop_running, "the backend stopped")
                if stopped:
                    log.info("%d shell command(s) stopped with the backend", stopped)
            await runtime.stop()
            # Last: the subprocesses a turn may still be holding a reference to. Closing
            # them before the turn would turn an orderly shutdown into a tool error. The owner
            # is asked rather than the stack, because only its task can close them cleanly.
            if mcp is not None:
                await mcp.shutdown()
            elif tools is not None:
                await tools.shutdown()

    app = FastAPI(
        title="Maximus", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None
    )
    # Installed even when the allowlist is empty: an empty allowlist means "no browser
    # origin at all", which must be a refusal rather than an unguarded endpoint.
    app.add_middleware(LoopbackCORSMiddleware, allowed_origins=allowed_origins)

    @app.get("/api/status")
    async def backend_status() -> dict[str, Any]:
        # Deliberately minimal and unauthenticated: it proves the process is alive and
        # nothing more. Model details require a session.
        return {"service": "maximus", "version": __version__, "protocol": PROTOCOL_VERSION}

    @app.post("/api/session")
    async def create_session(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> dict[str, Any]:
        if credentials is None or not _secrets.compare_digest(credentials.credentials, token):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token")
        return {"ticket": tickets.issue(), "expires_in_s": _TICKET_TTL_S}

    @app.post("/api/attachments")
    async def upload_attachment(
        upload: AttachmentUpload,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> dict[str, Any]:
        """Take one file's bytes and answer with the id of the copy. ADR-066.

        The same token as ``/api/session``, and deliberately not a ticket: a ticket is a socket's
        credential and it is single-use, so spending one on an HTTP request would break the
        reconnect that follows it. Nothing here is reachable without the per-launch token, which is
        the same reach the socket already has.

        The response carries an id and a display name and no path. The path is what the *model* is
        told about, later, inside the turn's own text — a page that learned where the copy lives has
        gained nothing it can use (it is granted no file APIs), and a transcript that echoed it
        would be showing the person a location they never wrote.
        """
        if credentials is None or not _secrets.compare_digest(credentials.credentials, token):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token")
        if conversations is None or conversations.attachments is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="this backend has no attachment store",
            )
        try:
            data = base64.b64decode(upload.data, validate=True)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="the file did not arrive as base64",
            ) from None
        store = conversations.attachments
        try:
            # The conversation is the one current *now*. If the person starts a new conversation
            # between attaching and sending, the id belongs to the old one and the turn is refused
            # rather than filing their file under a conversation they have already left — which is
            # also why an id from somewhere else cannot be used to reach another conversation's
            # files.
            saved = store.save(
                conversation_id=conversations.active_conversation_id(),
                name=upload.name,
                data=data,
                media_type=upload.media_type,
            )
        except AttachmentRejected as exc:
            # The message is written for the person, so it goes back as-is. Too big is a different
            # answer from "that is not a file I can take", and the UI says which one happened.
            too_big = "limit" in str(exc)
            raise HTTPException(
                # The current name for 413 in this starlette; the old one still resolves but emits
                # a deprecation warning into the log on every oversized upload.
                status_code=status.HTTP_413_CONTENT_TOO_LARGE if too_big
                else status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from None
        return {
            "id": saved.id,
            "name": saved.name,
            "bytes": saved.bytes,
            "media_type": saved.media_type,
        }

    @app.websocket("/ws")
    async def websocket_endpoint(
        ws: WebSocket, ticket: str = "", resume_from: int = 0, resume_launch: str = ""
    ) -> None:
        if not tickets.consume(ticket):
            # Reject before the upgrade completes: no unauthenticated socket is ever open.
            await ws.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        await ws.accept()
        # ``resume_launch`` names which process drew ``resume_from``. It is not a credential and it
        # is not checked for admission — the ticket above is the whole of the authorisation, and a
        # reconnect naming an id this process has never heard of is answered honestly rather than
        # refused. What it buys is the right answer to a number: a cursor carried across a relaunch
        # is not a position in this bus's sequence, and the bus cannot tell that from the digits
        # (ADR-130).
        subscription = bus.subscribe(replay_from=resume_from, resume_launch=resume_launch)

        def refuse(command_type: str, reason: str) -> None:
            """Answer a command this process could not carry out, without ending the session.

            Every command family has its own refusal frame for the "no" it planned for —
            ``settings.rejected``, ``mcp.rejected``, ``skills.rejected``. This is the answer for the
            "no" it did not plan for: a service raising something nobody wrote a handler for, or a
            frame that never parsed. The rule is the one ``_apply_settings`` already states for the
            settings patch — a bug in the service must not drop the socket — and the socket used to
            drop anyway: the exception ran out of this read loop, took the write loop and every
            queued command with it, and the person saw a reconnect spinner instead of learning that
            the click they made failed.
            """
            bus.publish(
                "command.failed",
                CommandFailed(command=command_type, reason=reason),
                replay=False,
            )

        async def pump_in() -> None:
            while True:
                # Read raw rather than through ``receive_json``: that helper raises on a binary
                # frame and on a text frame that is not JSON, and an exception out of here is a
                # dead session. A malformed frame is one client's mistake and belongs on the wire
                # as an answer, not in the teardown of a socket that may have a turn running.
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    raise WebSocketDisconnect(
                        int(message.get("code") or status.WS_1000_OK),
                        str(message.get("reason") or ""),
                    )
                text = message.get("text")
                if text is None:
                    refuse(
                        "<frame>",
                        "the frame was not a text message, so no command could be read from it",
                    )
                    continue
                try:
                    raw = json.loads(text)
                except ValueError:
                    refuse(
                        "<frame>",
                        "the frame was not JSON, so no command could be read from it",
                    )
                    continue
                try:
                    _handle_command(
                        raw,
                        runtime,
                        settings,
                        bus,
                        voice,
                        tools,
                        memory,
                        dream,
                        jobs,
                        queue=queue,
                        skills=skills,
                        conversations=conversations,
                        exports_dir=exports_dir,
                        browser=browser,
                        mcp=mcp,
                        mcp_store=mcp_store,
                        mcp_surface=mcp_surface,
                        mcp_catalog=mcp_catalog,
                        mcp_bundles_dir=mcp_bundles_dir,
                        # Only the conversation boundary needs it: a command in flight is stopped
                        # with the conversation it belongs to.
                        shell=shell,
                        documents=documents,
                        security=security,
                    )
                except Exception:
                    command_type = (
                        raw.get("type", "<frame>") if isinstance(raw, dict) else "<frame>"
                    )
                    log.exception("the backend faulted while handling %r", command_type)
                    refuse(str(command_type), _COMMAND_FAULT)

        async def pump_out() -> None:
            while True:
                event = await subscription.queue.get()
                await ws.send_json(event.model_dump(mode="json"))

        try:
            health = await provider.health()
            # The tool surface is read per socket, not fixed at startup: the servers are
            # connected inside the lifespan, and a capability list that named "tools" for a
            # server that failed to start would be a claim the process cannot support.
            surface = tools.surface() if tools is not None else None
            hello_capabilities = capabilities
            if surface is not None and surface.tools:
                hello_capabilities = (*hello_capabilities, "tools")
            # A separate capability from "tools", because they answer different questions and the
            # panel draws them apart: "the model can call tools right now" and "this build keeps
            # its own server definitions, which you may add to". A build that only inherited
            # another tool's servers has the first and not the second, and an "add a server" form
            # over it would be a control that answers nothing.
            if mcp_store is not None:
                hello_capabilities = (*hello_capabilities, "mcp")
            # A third question again: "this build will ask someone else's service what tool servers
            # exist". It is its own capability because it is the only one of the three that reaches
            # outside the machine, and a panel that offered a search box on a build without the
            # lookup wired in would be a control that answers nothing.
            if mcp_catalog is not None:
                hello_capabilities = (*hello_capabilities, "mcp.registry")
            # A fourth: "this build can take a whole .mcpb file and make a row out of it". It needs
            # the directory to unpack into and the file to record the row in — a bundle that
            # unpacked into a tree with nowhere to be written down would leave code on disk and no
            # server, which is the one outcome the whole design is built to prevent. It does not
            # need the registry: the file comes from the person's own picker as easily as from a
            # search hit, and a panel that hid *install from file* on a build with no search would
            # be hiding a control that answers fine. (The search hit's *install bundle* chip needs
            # this and ``mcp.registry`` together — the panel draws it on a search hit, there is
            # nothing to draw without the search.)
            if mcp_store is not None and mcp_bundles_dir is not None:
                hello_capabilities = (*hello_capabilities, "mcp.bundles")
            # A fifth: "this build can stage an effect tier for a tool you name". It is its own
            # capability because it is the door the classification wall has been pointing at since
            # ADR-069 without having one, and it needs the same two things the command itself
            # enforces — a settings file to stage into and a tool surface naming the row — so a
            # window that draws the picker draws a control that answers (ADR-157).
            if settings is not None and mcp_surface is not None:
                hello_capabilities = (*hello_capabilities, "mcp.classify")
            # Built through ``build_event`` like every other frame on this socket (A12,
            # 2026-11-12 audit). It used to be spelled out by hand, which skipped the two things
            # that function exists to add: the payload check against ``EVENT_MODELS`` — a hello
            # whose shape drifted would have reached the page unvalidated while every other
            # frame was checked — and the ``ts`` stamp, so the first frame of a connection was
            # the one frame on the wire with no time on it.
            await ws.send_json(
                build_event(
                    "session.hello",
                    SessionHello(
                        backend_version=__version__,
                        launch_id=bus.launch_id,
                        capabilities=hello_capabilities,
                        model=health.model,
                        max_context=health.max_context,
                        # The panel paints from what this process is using, not from what
                        # the UI assumes. Restart-required settings are included so the
                        # panel can say "this one needs a restart" instead of omitting them.
                        settings=settings.describe() if settings is not None else (),
                        # What the machine was found to have, and where the pipeline is now.
                        # A fresh page needs this before it decides whether to draw a
                        # microphone at all — see VoiceStatus.
                        voice=voice.status() if voice is not None else None,
                        # Which shell this machine turned out to have, and whether the next
                        # command will have a window (ADR-034). Absent means this process was
                        # never asked for a shell — the status bar draws no control for a
                        # capability that is not in this build, and a frame that said
                        # "unavailable" would be a different, rarer sentence: asked for, not
                        # found, with the places it looked in ``problems``.
                        shell=shell.status() if shell is not None else None,
                        # Whether this process could resolve a delegated worker, and where it
                        # would run (ADR-028). Absent means the section was off at launch —
                        # and the gate reads the service's own ``enabled``, not merely whether
                        # a service was handed over. The composition root passes ``None`` when
                        # the section is off, but a build that hands a *disabled* service over
                        # anyway must still send no field: measured in the real window
                        # 2026-10-30, where a disabled build painted "Delegation is on in this
                        # build's configuration" over a default ``entry`` of "worker"; the pin
                        # is ``test_hello_carries_no_delegation_field_when_the_section_is_off``
                        # in tests/test_server_ws.py.
                        # ``connected`` is read off the live tool stack rather than off the
                        # service, because "the plan resolved" and "the process is up" are two
                        # claims and only the second one justifies the word *running*.
                        delegation=(
                            delegation.status(
                                connected=bool(
                                    tools
                                    and delegation.armed
                                    and tools.hub.is_connected(delegation.server)
                                )
                            )
                            if delegation is not None and delegation.enabled
                            else None
                        ),
                        # Which browser this build turned out to be able to drive, and whether the
                        # next window will be visible (ADR-035). Present even when the probe found
                        # nothing, because the reason it found nothing is the useful part.
                        browser=browser.status() if browser is not None else None,
                        # Same for tools: which servers answered, which tools the model is
                        # actually offered, and every refusal with its reason (ADR-022).
                        tools=surface,
                        # ... and which servers exist at all, who defined each one, and whether
                        # this build may start it (ADR-036). The panel that adds a server paints
                        # from this.
                        mcp=mcp_surface("") if mcp_surface is not None else None,
                        # The permissions a fresh window is inheriting. Sent on every connect for
                        # the reason the transcript is: a page that opens mid-session has to be
                        # able to see — and revoke — what a card clicked earlier let through.
                        approvals=_approval_surface(tools),
                        # What the assistant holds about the user, painted on connect for the
                        # same reason the transcript is: a page that opens late should show the
                        # memory rather than wait for a command to make it appear.
                        memory=memory.surface() if memory is not None else None,
                        # The journal, painted on connect like the memory explorer: recent
                        # runs, what is waiting for a decision, and the schedule this process
                        # is actually keeping. ``None`` means there is no dream layer at all,
                        # which the panel shows differently from "off" and from "found nothing".
                        dream=dream.surface() if dream is not None else None,
                        # ... and the schedule this process is keeping: the definitions, the next
                        # run each one is owed, and the recent run log. Painted on connect like
                        # the journal, because "did my job run this morning" is a question a page
                        # that opens at noon should be able to answer without a command.
                        jobs=jobs.surface() if jobs is not None else None,
                        queue=queue.surface() if queue is not None else None,
                        # ... and the skills this build holds, with the budget they are injected
                        # under. Carried on connect for the same reason: a page that opens at
                        # noon should be able to say "two of your three activated skills fit the
                        # block" without asking, and must not claim "you have no skills" about a
                        # directory it has not read.
                        skills=skills.surface() if skills is not None else None,
                        # The document index (ADR-162). Absent means this build cannot paint the
                        # panel at all — no store, or no retrieval extra — which is also the state
                        # where the status bar draws no chip. Present means it can, and carries
                        # the panel's own opening sentences: the switch off, the database line,
                        # a walk another window started. Building it is a store read plus a
                        # settings read, so it costs the handshake nothing worth naming.
                        documents=documents.surface() if documents is not None else None,
                    ),
                    seq=bus.last_seq,
                ).model_dump(mode="json")
            )
            if subscription.stale_cursor is not None:
                # The cursor this socket named was drawn by a process that is gone. Nothing is
                # replayed on the strength of it, and no ``session.gap`` is sent: that frame's
                # ``missing`` is one bus's history minus one cursor, and subtracting another
                # process's number from this one's counts nothing. The window's history arrives on
                # the transcript frame below, and the hello above has already replaced its cursor,
                # so what this case owes anyone is a sentence in the log naming what was not
                # replayed and why. ``info`` and not ``warning`` because a relaunch is a normal
                # thing to happen to this socket — the shell brings a dead backend back on its own
                # (ADR-020) — and the frames between that launch and this reconnect are few.
                log.info(
                    "a reconnect asked to resume from %d, a cursor drawn by process %s; this "
                    "process is %s and has published %d frame(s) in its own sequence — none "
                    "replayed, because that number is not a position in it, and its history "
                    "arrives on the transcript frame",
                    resume_from,
                    subscription.stale_cursor,
                    bus.launch_id,
                    bus.last_seq,
                )
            if load_transcript is not None:
                await _send_transcript(ws, bus, load_transcript)
            if subscription.gap is not None:
                # The cursor this socket named sits behind the oldest frame the bus still holds, so
                # the replay about to follow it starts late, and no amount of replaying closes the
                # hole. Sent to this socket alone — the gap belongs to this reconnect and no other
                # window has anything to do with it — and stamped with the bus cursor rather than a
                # fresh sequence number, for the reason ``session.hello`` gives: a frame numbered
                # ahead of the replay would read as a duplicate to the page and swallow the replay.
                gap = subscription.gap
                await ws.send_json(
                    build_event(
                        "session.gap",
                        SessionGap(
                            resume_from=gap.resume_from,
                            oldest_seq=gap.oldest_seq,
                            missing=gap.missing,
                        ),
                        seq=bus.last_seq,
                    ).model_dump(mode="json")
                )
                log.warning(
                    "a reconnect resumed from %d; the bus holds nothing before %d, so %d frame(s) "
                    "were lost",
                    gap.resume_from,
                    gap.oldest_seq,
                    gap.missing,
                )
            for event in subscription.replay:
                await ws.send_json(event.model_dump(mode="json"))

            # Structured concurrency: whichever pump ends first takes the other with
            # it, so a disconnected client can never leave a handler — or a bus
            # subscription — alive.
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(pump_in)
                task_group.start_soon(pump_out)
        except WebSocketDisconnect:
            pass
        except BaseExceptionGroup as group:
            # When a client vanishes both pumps can fail at once. That is a normal
            # disconnect; anything else must still surface loudly.
            _, unrelated = group.split(lambda exc: isinstance(exc, WebSocketDisconnect))
            if unrelated is not None:
                log.error("websocket session failed: %s", unrelated)
                raise
        except Exception:
            log.exception("websocket session failed")
        finally:
            if subscription.dropped:
                # This socket could not drain as fast as the bus produced, so frames were shed from
                # its queue while it was open. They are not lost from the session: the replay buffer
                # still holds them, and the next reconnect asks for the cursor this one stopped at
                # and gets them back. What they are lost from is *this* window's copy of the turn,
                # which is why the count is written down — "the answer stopped making sense" is a
                # question this line answers, and nothing else in the process records it.
                # The bytes ride the sentence because the frames do not say what was lost: one
                # shed frame is 140 bytes of token or 5.6 MB of screenshot, and a count alone
                # cannot tell those two losses apart (ADR-112).
                log.warning(
                    "this socket fell behind the bus and lost %d frame(s) / %d KiB",
                    subscription.dropped,
                    subscription.dropped_bytes // 1024,
                )
            bus.unsubscribe(subscription)

    return app


async def _send_transcript(
    ws: WebSocket,
    bus: EventBus,
    load_transcript: Callable[[], ConversationTranscript],
) -> None:
    """Paint the stored conversation on a socket that has just said hello.

    Sent directly rather than through the bus, and carrying the bus cursor as its ``seq``
    exactly like ``session.hello`` does: the log is per-connection state. Putting it on the
    bus would replay a whole conversation to a reconnecting client that already has it, and
    would push the replay buffer's budget around for no reason.

    The read is synchronous and bounded (``TRANSCRIPT_LIMIT`` rows, local file), so it does
    not need a thread — a page load is the only time it happens.
    """
    try:
        payload = load_transcript()
    except Exception:
        # A conversation we cannot read is a degraded session, not a reason to drop the
        # socket: the model still has its in-memory history and can keep answering.
        log.exception("could not read the stored conversation — continuing without it")
        return

    if not payload.messages:
        return  # nothing to paint; the UI's empty state is the correct one

    await ws.send_json(
        build_event("conversation.transcript", payload, seq=bus.last_seq).model_dump(mode="json")
    )


# Strong references to in-flight command tasks. An unreferenced task can be garbage
# collected before it finishes, which would silently drop a submit or a cancel.
_pending: set[asyncio.Task[Any]] = set()

#: What a person is told when a command faults. Deliberately not the exception: the traceback and
#: the local names inside it belong to the log, and a page that shows a stack frame has been handed
#: a path on this machine for no use it can make of it.
_COMMAND_FAULT = "the backend faulted while handling this command — the details are in its log"

# (A-minor, 2026-11-12 audit) Whether a conversation boundary is running RIGHT NOW. Both
# ``_start_conversation`` and ``_load_conversation`` await inside it — stopping a turn and
# waiting for it to record — and only after those awaits do they move the store's append
# target. Two boundary frames in a row (a double-click, or two windows) therefore both pass
# their turn checks while the first press is still mid-stop, and both go on to move the
# store: the red that pins this (test_persistence, 2026-11-12) shows the second boundary
# closing the conversation the FIRST press had just opened, ``closed_messages: 0``. One
# boundary at a time, claimed below and released in a ``finally``; the refused press answers
# honestly on its own frame type rather than being swallowed. The check-and-set has no
# ``await`` between its halves, so on one event loop it is atomic — the same argument
# ``TurnRuntime.submit`` makes about ``self._active``. This is process state, which is what a
# conversation boundary is: one store, one append target, whatever number of windows press.
_boundary_in_flight = False


def _claim_boundary() -> bool:
    """Take the one boundary slot, or answer ``False`` for the press that found it taken."""
    global _boundary_in_flight
    if _boundary_in_flight:
        return False
    _boundary_in_flight = True
    return True


def _release_boundary() -> None:
    global _boundary_in_flight
    _boundary_in_flight = False


#: The sentence a press gets when a boundary is already moving. Both boundary shapes say the
#: same thing about the same race, in their own frame's words.
_BOUNDARY_BUSY_NEW = (
    "a new conversation was already being started, so this press changed nothing. "
    "Wait for it and try again."
)
_BOUNDARY_BUSY_LOAD = (
    "a new conversation was already being started, so this conversation was not loaded. "
    "Wait for it and try again."
)


def _spawn(
    coro: Coroutine[Any, Any, Any], *, bus: EventBus, command_type: str
) -> None:
    """Run one command's work on its own task, and report it if that task faults.

    The task exists so the socket keeps reading while the work is out — a run, a relaunch, a model
    call — and the same property that makes it necessary makes it invisible: an exception raised
    inside a task nobody awaits is never seen by the code that started it. asyncio prints it once
    to the log and moves on, which leaves the person's click followed by nothing at all. The done
    callback is what closes that: the fault still reaches the log, and it also reaches every window
    as the same ``command.failed`` frame the synchronous path publishes.
    """
    task = asyncio.create_task(coro)
    _pending.add(task)
    task.add_done_callback(_pending.discard)
    task.add_done_callback(
        lambda finished: _report_task_fault(finished, bus=bus, command_type=command_type)
    )


def _report_task_fault(task: asyncio.Task[Any], *, bus: EventBus, command_type: str) -> None:
    if task.cancelled():
        # A cancelled command is an answer, not a fault: the person pressed Stop, or shutdown
        # asked for it. Reporting it as a failure would put a fault notice over a stop the person
        # chose.
        return
    fault = task.exception()
    if fault is None:
        return
    log.exception("the backend faulted while handling %r", command_type, exc_info=fault)
    bus.publish(
        "command.failed",
        CommandFailed(command=command_type, reason=_COMMAND_FAULT),
        replay=False,
    )


def _handle_command(
    raw: Any,
    runtime: TurnRuntime,
    settings: SettingsService | None,
    bus: EventBus,
    voice: VoicePipeline | None = None,
    tools: ToolStack | None = None,
    memory: MemoryStore | None = None,
    dream: DreamScheduler | None = None,
    jobs: JobScheduler | None = None,
    queue: QueueEngine | None = None,
    skills: SkillsService | None = None,
    conversations: ConversationStore | None = None,
    exports_dir: Path | None = None,
    browser: BrowserSession | None = None,
    mcp: ServerController | None = None,
    mcp_store: McpServerStore | None = None,
    mcp_surface: Callable[[str], McpSurface] | None = None,
    mcp_catalog: RegistryCatalog | None = None,
    mcp_bundles_dir: Path | None = None,
    shell: ShellService | None = None,
    documents: DocumentsService | None = None,
    security: SecurityStore | None = None,
) -> None:
    """Dispatch an inbound command. Unknown shapes are ignored, never fatal.

    "Never fatal" is not a claim this function makes about its own handlers — a store raising an
    ``IntegrityError`` is not something the dispatch can promise against. It is a claim about the
    contract with the caller: the read loop catches what a handler raises, answers it with
    ``command.failed``, and keeps the socket open. Work that leaves this function on a task is
    covered the same way by :func:`_spawn`.
    """
    if not isinstance(raw, dict):
        return
    command = parse_command(raw)
    if command is None:
        # Two different no's, and only one of them is silence. A type this backend has never heard
        # of is a newer page against an older backend and is dropped as the contract says. A type it
        # knows, arriving with a field it will not take, is a button someone pressed — and the panel
        # that pressed it is waiting for a frame that will not come.
        refusal = command_rejection(raw)
        if refusal is None:
            log.debug("ignoring unrecognised client message: %r", raw.get("type"))
            return
        log.info("command %r refused: %s", raw.get("type"), refusal)
        bus.publish(
            "command.failed",
            CommandFailed(command=str(raw.get("type", "<frame>")), reason=refusal),
            replay=False,
        )
        return

    if command.type == "turn.submit":
        # The ids ride through unchanged. This layer does not look them up, resolve them or
        # decide anything about them — the runtime asks the store, and the store refuses an id
        # that belongs to a different conversation (ADR-066).
        _spawn(
            runtime.submit(command.text, command.attachments),
            bus=bus,
            command_type=command.type,
        )
    elif command.type == "turn.cancel":
        _spawn(
            _cancel_turn(runtime, command.turn_id, command.reason, tools=tools, shell=shell),
            bus=bus,
            command_type=command.type,
        )
    elif command.type == "thinking.show":
        # Not spawned: recording a click has nothing asynchronous about it, and the answer is
        # the next reasoning delta rather than a frame of its own. The channel stays shut until
        # this line runs (ADR-087), and nothing else in this process opens it.
        runtime.apply_thinking_shown(command.shown)
    elif command.type == "health.refresh":
        _spawn(runtime.refresh_health(), bus=bus, command_type=command.type)
    elif command.type == "llm.test":
        # Answered on the bus, like every other state change: two windows can be open, and the
        # second one is entitled to see that a probe was run. It carries the endpoint it reached,
        # which is the whole point — the chip says "connected", this says connected *to what*.
        _spawn(runtime.test_connection(), bus=bus, command_type=command.type)
    elif command.type == "rag.test":
        # The settings panel's second probe (ADR-196), published on the bus for the same two-
        # windows reason as ``llm.test``. The spawn is not optional: the dial is a socket that
        # can take the whole connect timeout, and a reading loop parked on it is a loop that
        # cannot take the frames sitting behind it.
        _spawn(_answer_rag_test(settings, bus), bus=bus, command_type=command.type)
    elif command.type == "conversation.new":
        # A coroutine since 2026-10-16: taking a boundary while a turn is running means stopping
        # that turn and waiting for it to finish recording. The answer is still the one
        # ``conversation.started`` frame either way, so what a client sees has the same shape
        # whether this closed the conversation or refused to.
        _spawn(
            _start_conversation(runtime, conversations, bus, tools=tools, shell=shell),
            bus=bus,
            command_type=command.type,
        )
    elif command.type == "history.load":
        # The one history command that is not synchronous. Adopting a conversation may have to stop
        # a running answer and wait for it to record, which is a coroutine for exactly the reason
        # ``conversation.new`` became one on 2026-10-16 — and the reason is not cosmetic: the
        # exchange has to be filed under the conversation being left, which means the append target
        # cannot move until it has been filed.
        _spawn(
            _load_conversation(
                command, runtime, conversations, bus, exports_dir, tools=tools, shell=shell
            ),
            bus=bus,
            command_type=command.type,
        )
    elif command.type.startswith("history."):
        # Synchronous, and it stays that way on purpose. A list read, a delete that cascades three
        # tables, and one small file write are all bounded work on storage this process owns: no
        # network, no subprocess, no model. That is the property that makes holding the read loop
        # for it acceptable, and it is the same one ``_answer_memory`` leans on. An export that grew
        # into a zip of every conversation would have to move to ``_spawn``; the limit is one
        # conversation's messages written to one file. ``history.load`` is routed above, because
        # stopping a turn is none of those things.
        _answer_history(command, bus, conversations, exports_dir)
    elif command.type == "security.list":
        # Synchronous on the same measured property as the history reads: two bounded paged
        # reads of storage this process owns — no network, no subprocess, no model.
        _answer_security(command, bus, security, settings)
    elif command.type == "settings.update":
        _apply_settings(
            command.patch,
            settings,
            bus,
            browser=browser,
            mcp=mcp,
            mcp_store=mcp_store,
            mcp_surface=mcp_surface,
        )
    elif command.type == "settings.restart":
        _request_restart(settings, bus)
    elif command.type == "voice.start":
        # The answer comes back as a voice.state event rather than a reply on this socket:
        # two windows can be open, and a microphone that is on is visible to both. A refusal
        # carries the reason — no recogniser, no devices, a device name that is not one —
        # because "it did not start" is not something a user can act on.
        if voice is None:
            bus.publish(
                "voice.state",
                VoiceStateUpdated(state="error", detail="this build has no voice pipeline"),
                replay=False,
            )
        else:
            _spawn(voice.enable(command.device), bus=bus, command_type=command.type)
    elif command.type == "voice.stop" and voice is not None:
        _spawn(voice.disable(), bus=bus, command_type=command.type)
    elif command.type == "voice.interrupt" and voice is not None:
        # Cut the sentence, keep the microphone. The answer to the click is the `voice.state`
        # frame the pipeline publishes on the way out of the sentence it was speaking — back to
        # whatever the panel showed before it, which is the state the person expects to land in.
        # Nothing is published when nothing was talking, and that is the idempotent reading: a
        # second window clicking an already-silent chip should not produce a fault over a room
        # that is already quiet.
        _spawn(voice.interrupt(), bus=bus, command_type=command.type)
    elif command.type == "approval.decide":
        # Answered on the bus, like every other state change: the card may be open in one
        # window and the turn waiting in another, and a decision that resolved nothing has
        # to be visible as "that card had already expired" rather than as a click that did
        # nothing.
        _answer_approval(command.approval_id, command.decision, bus, tools)
    elif command.type == "approvals.revoke":
        # Narrower than a decision, and it only ever narrows: this can remove a permission, never
        # add one, which is why it needs no confirmation of its own.
        _revoke_approval_grant(command.tool, bus, tools)
    elif command.type.startswith("memory."):
        _answer_memory(command, bus, memory)
    elif command.type.startswith("dream."):
        _answer_dream(command, bus, dream, memory)
    elif command.type.startswith("job."):
        _answer_jobs(command, bus, jobs)
    elif command.type.startswith("queue."):
        _answer_queue(command, bus, queue)
    elif command.type.startswith("skill."):
        # The four file operations are synchronous — a write is one small JSON file, and a person
        # editing a skill should see the new list in the same round trip. Distilling is not: it is
        # a model call, and holding this handler for it would stop that socket reading anything
        # else, including the cancel it might want to send. Neither is a search or a download
        # (ADR-093): one is a network call made by another program and the other clones a
        # repository, and both are bounded by a deadline the handler could not enforce if it ran
        # them itself.
        _answer_skills(command, bus, skills)
    elif command.type.startswith("mcp."):
        # Async, and deliberately so: adding a server means starting a process, and that work
        # belongs to the owner task (ADR-036) rather than to this handler. A refusal comes back as
        # ``mcp.rejected`` with the reason and the offending fields, because "the panel did
        # nothing" is not something a person can act on.
        _spawn(
            _answer_mcp(
                command,
                bus,
                mcp,
                mcp_store,
                mcp_surface,
                mcp_catalog,
                browser=browser,
                settings=settings,
                bundles_dir=mcp_bundles_dir,
            ),
            bus=bus,
            command_type=command.type,
        )
    elif command.type == "help.open":
        # Also off the socket, for the same reason in miniature: handing a file to the shell is a
        # call into the operating system, and an OS that is deciding which program owns an HTML
        # file is not a call to hold a reading loop on. Both outcomes are published, because a
        # button that goes quiet on a build with no help directory is indistinguishable from a
        # click that was dropped, and the two need different sentences.
        _spawn(_open_help(bus), bus=bus, command_type=command.type)
    elif command.type.startswith("about."):
        # Off the socket for the same reason as the help: answering this means reading four
        # manifests, one markdown report and — on a source checkout — asking git three questions.
        # None of it is slow on a warm machine and all of it can be slow on a cold one, and a
        # reading loop held open for a subprocess is a loop that is not reading the cancel that
        # might be sitting behind it.
        _spawn(_answer_about(command, bus), bus=bus, command_type=command.type)
    elif command.type.startswith("documents."):
        # Spawned whole, and that is the acceptance criterion, not a style choice (ADR-162): a
        # walk is measured in minutes-to-tens-of-minutes, and the socket must still be reading —
        # and still able to take the ``documents.stop`` frame that ends the walk — while one
        # runs. The service publishes its own progress and state frames; what comes back through
        # ``_spawn``'s net is only a fault it did not turn into a sentence itself.
        _spawn(
            _answer_documents(command, bus, documents), bus=bus, command_type=command.type
        )
    elif command.type == "pictures.save":
        # Spawned whole for 172's reason at the second dialog: a save box sits open on
        # the person's desktop for as long as they take, and a reading loop held open
        # for a native window is a loop that is not reading the frames behind it. The
        # handler owns every outcome — the save frame or a refusal sentence — the way
        # ``_open_help`` owns the two outcomes of a help press.
        _spawn(_answer_picture_save(command, bus), bus=bus, command_type=command.type)


async def _answer_rag_test(settings: SettingsService | None, bus: EventBus) -> None:
    """Dial the vector database's configured address once and answer with what answered (ADR-196).

    The thread is ``anyio``'s for the help-page and about reason: the dial leaves this process,
    and the socket has other things it might need to read while it is out. The settings store
    can be absent — and the answer goes *in the frame*, not into a refused press: a person who
    pressed a button is owed a sentence, and "this process carries no settings store" is one.

    ``reachable`` is ``report.ok or report.collection_missing``, the frame's definition of the
    word: a database that answers with no collection is alive and empty, not dead, and the
    ladder already wrote the distinct sentences — the frame carries them rather than coining
    shorter near-misses. ``enabled`` is read from the live config because the probe deliberately
    measures the address, not the switch; the panel spells the difference out.

    The latency spans the whole dial — queue for the thread included — because that is the
    span the person waited on. The LLM probe times its request inside the client; this one has
    no client of its own to instrument, and an honest clock around the call beats a precise one
    around the wrong interval.
    """
    if settings is None:
        bus.publish(
            "rag.tested",
            RagTested(
                reachable=False,
                detail="this process carries no settings store — there is no address to dial",
            ),
            replay=False,
        )
        return
    rag = settings.config.rag
    started = time.perf_counter()
    report = await anyio.to_thread.run_sync(probe_connection, rag)
    bus.publish(
        "rag.tested",
        RagTested(
            reachable=report.ok or report.collection_missing,
            collection_missing=report.collection_missing,
            enabled=rag.enabled,
            address=report.address,
            version=report.version,
            collection=rag.collection,
            points=report.points,
            latency_ms=round((time.perf_counter() - started) * 1000.0, 1),
            detail=report.reason,
        ),
        replay=False,
    )


async def _answer_documents(
    command: AnyCommand, bus: EventBus, documents: DocumentsService | None
) -> None:
    """Answer one Documents-panel command (ADR-162).

    A build with no documents layer answers with the reason instead of ignoring the click —
    the ``dream``/``jobs`` pattern, in its exact shape: a panel that pressed a button and got
    silence is the failure this socket's whole refusal doctrine exists to prevent. The
    surface/frames all come from the service; this function routes, and the only thing it
    publishes itself is the repaint after a synchronous source edit.
    """
    if documents is None:
        bus.publish(
            "documents.state",
            DocumentsSurface(problem="this build has no documents layer"),
            replay=False,
        )
        return

    if command.type == "documents.list":
        bus.publish("documents.state", documents.surface(), replay=False)
        if command.query or command.root:
            # ADR-167: a non-empty query answers a cross-corpus page and the ``root`` half is
            # ignored inside ``files_payload`` — the search is folder-agnostic by the person's
            # own wording, so the router does not pretend a root scopes it.
            bus.publish(
                "documents.files",
                documents.files_payload(command.root, command.query),
                replay=False,
            )
        if documents.wants_database_line():
            # One database dial per process, answered off-loop by the same ``to_thread`` the
            # walks use, and it repaints when it lands. The panel opened; the panel asked what
            # the database says; the answer must not park the loop for a connect timeout.
            _spawn(
                documents.refresh_database_line(), bus=bus, command_type=command.type
            )
        return

    if command.type == "documents.add_source":
        documents.add_source(command.root)
        documents.publish_state()
        return

    if command.type == "documents.remove_source":
        # Awaited inside this spawned task — the Qdrant half of the removal is a socket, and a
        # wedged container parking this task parks nothing except the task (the socket reads on).
        await documents.remove_source(command.root)
        return

    if command.type == "documents.index":
        await documents.index(command.root)
        return

    if command.type == "documents.walk_all":
        # Spawned whole like every documents command (ADR-166): walking every declared folder
        # IS the minutes-to-tens-of-minutes run, and the socket must keep reading while it
        # sequences — including the ``documents.stop`` frame that ends the whole sequence,
        # not just the folder walking when the press lands.
        await documents.walk_all()
        return

    if command.type == "documents.update_file":
        # Awaited like ``documents.index`` (ADR-167): one file can still spend the extractor
        # guard's 120 s wall and an embed batch's seconds, and the socket keeps reading either
        # way — the answer is the service's frames, and a refusal is its sentence, not this
        # function's. It is NOT a doc_runs writer: the ledger keeps its one author, the clock.
        await documents.update_file(command.path, command.query)
        return

    if command.type == "documents.remove_file":
        # Awaited like ``remove_source``: the Qdrant half is a socket, and a wedged container
        # parking this task parks nothing except the task.
        await documents.remove_file(command.path, command.query)
        return

    if command.type == "documents.map":
        # Awaited like the reads that touch a socket (ADR-170): the scroll is paged requests
        # and the aggregate/project runs on a worker thread — ``_map_work`` publishes nothing
        # on its own, it returns the whole answer — so the socket keeps reading either way; a
        # running walk is met with its own refusal sentence, and otherwise the map arrives as
        # one frame. ADR-174 rides the SAME awaited read: the keywords embed and the chosen
        # layout both happen inside ``_map_work``'s worker-thread sentence-catch, so the
        # router still adds no judgement of its own — it routes, the service answers.
        # ADR-178's fourth parameter rides the same route unchanged: the floor is the
        # person's number, and the router neither reads it nor reasons about it.
        await documents.get_map(
            command.max_nodes, command.layout, command.query, command.min_cosine
        )
        return

    if command.type == "documents.open_file":
        # Awaited: ``startfile`` is milliseconds, and the answer is the service's frames —
        # the hand-off sentence on success, a refusal sentence on refusal, like every other
        # answer on this chain. The router adds no judgement of its own, least of all about
        # which application answers the association.
        await documents.open_file(command.path)
        return

    if command.type == "documents.pick_folder":
        # Awaited like ``open_file`` (ADR-172): the dialog blocks its worker thread
        # for as long as the person takes — that IS a dialog — and the task was
        # spawned whole above, so the socket keeps reading and answering while it
        # sits open on the desktop. The answer is the service's frame — the pick
        # frame or a refusal sentence — and the router adds no judgement of its own,
        # least of all about which folder the person's own hand chose.
        await documents.pick_folder()
        return

    if command.type == "documents.stop":
        if not documents.stop(command.root):
            running = documents.surface().running_root
            bus.publish(
                "command.failed",
                CommandFailed(
                    command=command.type,
                    reason=(
                        "nothing is walking right now — there is no run to stop"
                        if not running
                        else f"the root you asked to stop ({command.root!r}) is not the one "
                        f"walking ({running!r})"
                    ),
                ),
                replay=False,
            )
        return


async def _answer_about(command: AnyCommand, bus: EventBus) -> None:
    """Answer one About-panel command: re-read what this build is, or hand over its licence report.

    Both outcomes are published rather than returned, like every other command here: the panel
    repaints from what the process reported, and a click that met a build with no report says so in
    the panel instead of going quiet.
    """
    if command.type == "about.open_report":
        # The path is chosen here, from the two names this build can carry, and never taken from the
        # client — the same rule that makes `help.open` take no argument.
        path = about.report_path()
        if path is None:
            bus.publish(
                "about.report",
                AboutReport(
                    handed=False,
                    detail=f"this build carries no {about.BUNDLE_REPORT} or {about.REPO_REPORT}",
                ),
                replay=False,
            )
            return
        handed, detail = await anyio.to_thread.run_sync(helppages.open_in_browser, path)
        bus.publish("about.report", AboutReport(handed=handed, detail=detail), replay=False)
        return
    state = await anyio.to_thread.run_sync(about.describe, LAUNCHED_AT)
    bus.publish("about.state", AboutState.model_validate(state), replay=False)


async def _open_help(bus: EventBus) -> None:
    """Hand this build's help index to the operating system, and report which way it went.

    There is no argument to validate because there is no argument: :mod:`maximus.helppages` works
    out the path from the folder this process was started from, so the only thing a client can
    choose is whether the help is asked for. The thread is ``anyio``'s rather than a hand-rolled
    one for the same reason the MCP calls are — the call leaves this process, and the socket has
    other things it might need to read while it is out.
    """
    page = helppages.index_page()
    if page is None:
        bus.publish(
            "help.refused",
            HelpRefused(
                reason="this build ships no help pages — the help folder is missing next to "
                "maximus-backend.exe"
            ),
            replay=False,
        )
        return
    handed, detail = await anyio.to_thread.run_sync(helppages.open_in_browser, page)
    if handed:
        bus.publish("help.opened", HelpOpened(path=detail), replay=False)
    else:
        bus.publish("help.refused", HelpRefused(reason=detail), replay=False)


async def _answer_picture_save(command: PictureSaveCommand, bus: EventBus) -> None:
    """Answer one save press over a picture the page is showing (ADR-191).

    The order of the checks is the argument for the whole feature. The bytes are not
    trusted — they came from the page, and the page got them from a third-party
    subprocess — so this process re-reads what they are, with the one sniffer ADR-152
    shares with the attachment side, BEFORE any window is raised: a person must never be
    invited to name a file that was never going to be written. The place is not trusted
    either, in the opposite direction — it is the one thing this process may not choose:
    it is born in the person's own dialog, and a frame that could carry a path would put
    this process in the business of writing wherever a client says. Between the two sits
    the one-picture ceiling, and every refusal says its reason in a sentence — the
    house's doctrine, because a save button that goes quiet is a click that was dropped.

    The dialog blocks its worker thread for as long the person takes — that IS a dialog —
    and the task was spawned whole in the router, so the socket keeps reading either way.
    """
    try:
        raw = base64.b64decode(command.data, validate=True)
    except ValueError:
        bus.publish(
            "command.failed",
            CommandFailed(
                command="pictures.save",
                reason="the save frame carried bytes that are not base64 — refused "
                "before any dialog opened",
            ),
            replay=False,
        )
        return
    if not raw or len(raw) > MAX_RESULT_IMAGE_BYTES:
        bus.publish(
            "command.failed",
            CommandFailed(
                command="pictures.save",
                reason=(
                    "the save frame carried no bytes at all"
                    if not raw
                    else f"that picture is past the {MAX_RESULT_IMAGE_BYTES} bytes one "
                    "picture this build carries — the save was refused before any "
                    "dialog opened"
                ),
            ),
            replay=False,
        )
        return
    mime = mime_of(raw)
    if mime == "":
        bus.publish(
            "command.failed",
            CommandFailed(
                command="pictures.save",
                reason="those bytes are not a picture this page paints — the sniffer "
                "found no picture in them; refused before any dialog opened",
            ),
            replay=False,
        )
        return
    try:
        chosen = await anyio.to_thread.run_sync(ospick.save_picture, command.suggested, mime)
    except ospick.PickerUnavailable as exc:
        # The packaged-build posture ADR-172 discloses rather than promises, at the
        # second dialog: a build with no Tk owes this press a sentence, never a trace.
        bus.publish(
            "command.failed",
            CommandFailed(command="pictures.save", reason=str(exc)),
            replay=False,
        )
        return
    if not chosen:
        # Closing the dialog is the person answering, not a fault — the cancel posture
        # of the pick frame, sentence and all, with the refusal route left shut.
        bus.publish(
            "pictures.save",
            PictureSaved(
                path="",
                size_bytes=0,
                sentence="you closed the save dialog without choosing — nothing was written",
            ),
            replay=False,
        )
        return
    try:
        # The write rides a worker thread like the dialog before it: up to a picture's
        # ceiling of bytes to a disk that might be a spinning one is not something the
        # reading loop should ever sit through.
        await anyio.to_thread.run_sync(Path(chosen).write_bytes, raw)
    except OSError as exc:
        bus.publish(
            "command.failed",
            CommandFailed(
                command="pictures.save",
                reason=f"the operating system refused the write: {exc.strerror or exc}",
            ),
            replay=False,
        )
        return
    bus.publish(
        "pictures.save",
        PictureSaved(
            path=chosen,
            size_bytes=len(raw),
            sentence=f"saved {chosen} — {len(raw)} bytes written to the place your "
            "own hand chose in the dialog",
        ),
        replay=False,
    )


async def _cancel_turn(
    runtime: TurnRuntime,
    turn_id: str,
    reason: CancelBy,
    *,
    tools: ToolStack | None,
    shell: ShellService | None,
) -> None:
    """Answer ``turn.cancel``: stop the turn, and stop what that turn left running on this machine.

    ``TurnRuntime.cancel`` closes the HTTP stream and unwinds the coroutine, and that is where it
    stops. Two things outlive it, and both are the same two that a conversation boundary stops
    (``_start_conversation``, steps 1 and 3):

      * an approval card still open — its Allow button would resolve a ledger entry nobody is
        waiting on any more, and a session grant recorded for a call that never ran is a permission
        the person on screen never actually saw happen;
      * a shell command handed to a worker thread. Cancelling the ``await`` does not touch the
        thread, and it certainly does not touch the process that thread started. This is the one
        that bites: someone presses Stop on a turn that was running ``Remove-Item``, and the answer
        on screen stops while the deletion carries on. A Stop button that only stops the *text* is
        the lie this project refuses everywhere else.

    The order is the boundary's in effect, and differs from it in one place, for a reason of this
    handler's own. ``runtime.cancel`` goes first because it is the only call that knows whether
    this id is the turn still running — refusing another turn's card on the strength of a stale id
    would be stopping a turn the person did not ask to stop. It does not await, and neither does
    the ``cancel_all`` that follows it, so the card is closed in the same pass the task is marked:
    the property the boundary's ordering protects — no click landing between the refusal and the
    cancel, and no chance for the turn to take a refusal as a result and ask for another round —
    holds either way round. The commands go last, for the boundary's reason: a cancelled ``await``
    does not stop the worker thread or the process it started, and stopping one earlier would let
    a turn read its own death as a command result. Nothing here is waited for — the Stop button
    must answer at once, which is exactly why ``cancel_and_settle`` exists for the cases that do.
    """
    if not await runtime.cancel(turn_id, reason=reason):
        # Not this turn: a second window that was slow, or a card whose turn ended on its own.
        # Stopping this machine's running commands on the strength of a stale id would be stopping
        # them for a turn that is still going.
        return
    if tools is not None:
        tools.approvals.cancel_all("the turn was cancelled")
    if shell is not None:
        # Off the event loop: ``taskkill`` is a subprocess, and this handler answers a socket.
        stopped = await asyncio.to_thread(shell.stop_running, "the turn was cancelled")
        if stopped:
            log.info("%d shell command(s) stopped with the turn", stopped)


class ConversationStopSeam(Protocol):
    """The stop both conversation boundaries share: read the turn, cancel it, wait.

    A ``TurnRuntime`` answers all of it and every real call site hands over the whole
    runtime — these Protocols name the seam so the checker states the requirement instead
    of a docstring doing it alone. The 2026-11-12 audit made the seam worth naming: the
    boundary windows (A3's late turn landing inside a load, A-minor's double press inside
    a stop) are tested against shape fakes that answer exactly these calls, and a checker
    told the parameter is a full ``TurnRuntime`` rightly refuses those fakes. Narrowing
    to what the two inners read — nothing here forwards ``runtime`` on to anything that
    would want more — keeps the real posture honest (a TurnRuntime still satisfies it
    structurally) and puts the boundary's real dependency in the signature. Each boundary
    then adds the one move it makes after the stop, so a fake for the new-conversation
    window is not held to ``load_history`` it never answers, and vice versa.
    """

    @property
    def active_turn_id(self) -> str | None: ...

    async def cancel_and_settle(
        self, turn_id: str, *, reason: CancelBy = "user"
    ) -> bool: ...


class ConversationNewRuntime(ConversationStopSeam, Protocol):
    def start_new_conversation(self) -> bool: ...


class ConversationLoadRuntime(ConversationStopSeam, Protocol):
    def load_history(self, history: list[Message]) -> bool: ...


async def _start_conversation(
    runtime: ConversationNewRuntime,
    conversations: ConversationStore | None,
    bus: EventBus,
    *,
    tools: ToolStack | None = None,
    shell: ShellService | None = None,
) -> None:
    """One conversation boundary at a time, and the second press is told so out loud.

    The claim and the ``finally`` are this whole function; :func:`_start_conversation_inner`
    is the boundary itself. Without the claim, two ``conversation.new`` frames — a
    double-click, or two windows — both reach the stop-and-wait awaits, and both move the
    store afterwards (A-minor, 2026-11-12 audit; the pin shows the second boundary closing
    the conversation the first had just opened). The refused press answers on the same
    ``conversation.started`` frame the accepted one uses, with a ``problem``, so the window
    learns what its second click did rather than watching an answer that contradicts the
    first. See ``_boundary_in_flight`` for why one slot is process state, not per-window.
    """
    if conversations is None:
        bus.publish(
            "conversation.started",
            ConversationStarted(problem="this build has no conversation store"),
            replay=False,
        )
        return
    if not _claim_boundary():
        log.info("a second new-conversation press arrived mid-boundary; it moved nothing")
        bus.publish(
            "conversation.started",
            ConversationStarted(problem=_BOUNDARY_BUSY_NEW),
            replay=False,
        )
        return
    try:
        await _start_conversation_inner(runtime, conversations, bus, tools=tools, shell=shell)
    finally:
        _release_boundary()


async def _start_conversation_inner(
    runtime: ConversationNewRuntime,
    conversations: ConversationStore | None,
    bus: EventBus,
    *,
    tools: ToolStack | None = None,
    shell: ShellService | None = None,
) -> None:
    """Close one conversation, open the next, and tell every window it happened.

    The order is the whole care this takes: stop what is running, wait for it, ask the store,
    move the store, then drop the in-memory history. A database that refuses the boundary leaves
    the running conversation exactly as it was — blank history and an unchanged store would be a
    conversation the user cannot get back. Nothing here deletes anything;
    ``ConversationNewCommand`` says why that is the one thing this button must not be able to do.

    **What a running turn does to this, and what changed on 2026-10-16.** This used to refuse
    while a turn was in flight, and the button was greyed out for the same reason. The invariant
    behind that was right — ``_record`` files the exchange under whatever conversation is
    current when the turn *finishes*, so a boundary moved mid-turn puts the old conversation's
    last answer in the new one — but the interface was wrong: the person reaching for this
    button is usually reaching for it because the answer on screen has gone wrong, and they were
    the one person this refused. So the turn is stopped first, in the order that makes the stop
    real:

    1. every open approval question is answered as a refusal — before the cancel, and with no
       ``await`` between the two so the turn cannot resume off that answer and start another
       round. ``ApprovalLedger.wait`` returns a refusal rather than raising, which is what lets
       the runner publish ``approval.decided`` and the card on screen say what happened to it,
       instead of sitting there over a turn that no longer exists;
    2. the turn is cancelled and **waited for** (``cancel_and_settle``) — the boundary must not
       move until the exchange has been filed, which is the invariant above;
    3. every command still running on this machine is stopped. Last, because a cancelled await
       does not stop the worker thread or the process it started, and stopping one earlier would
       let the turn read its own death as a command result and ask for another round.

    If the turn does not settle, nothing moves. ``replay=False``: this is a boundary, not
    history. A window that reconnects an hour later gets the conversation it should be showing
    from its own transcript frame, and replaying the boundary on top of it would clear a
    transcript that is already correct.
    """
    if conversations is None:
        bus.publish(
            "conversation.started",
            ConversationStarted(problem="this build has no conversation store"),
            replay=False,
        )
        return

    cancelled = False
    turn_id = runtime.active_turn_id
    if turn_id is not None:
        cancelled = True
        log.info(
            "a new conversation was started while turn %s was running — stopping it first", turn_id
        )
        if tools is not None:
            tools.approvals.cancel_all("a new conversation was started")
        if not await runtime.cancel_and_settle(turn_id, reason="user"):
            # The turn was stopped and did not finish unwinding. Half a boundary is worse than
            # none, so the conversation stays where it is and says so.
            log.warning("turn %s did not settle, so the conversation was not closed", turn_id)
            bus.publish(
                "conversation.started",
                ConversationStarted(
                    problem=(
                        "the running turn was stopped but did not finish in time, so the "
                        "conversation was left as it was. Try again."
                    )
                ),
                replay=False,
            )
            return
        if shell is not None:
            # Off the event loop: ``taskkill`` is a subprocess, and this handler answers a
            # socket. The turn is gone by now, so whatever the command returns goes nowhere.
            stopped = await asyncio.to_thread(
                shell.stop_running, "a new conversation was started"
            )
            if stopped:
                log.info("%d shell command(s) stopped with the conversation", stopped)
        if runtime.active_turn_id is not None:
            # A turn started while this handler was waiting above. Everything from here is
            # synchronous, so saying no now is the last chance to say it honestly — and the
            # conversation is still intact, because the store has not been touched yet.
            bus.publish(
                "conversation.started",
                ConversationStarted(
                    problem=(
                        "a new turn started while the running one was being stopped, so the "
                        "conversation was left as it was. Stop that turn and try again."
                    )
                ),
                replay=False,
            )
            return

    try:
        boundary = conversations.start_conversation()
    except Exception:
        log.exception("could not close the conversation — leaving it open and the history intact")
        bus.publish(
            "conversation.started",
            ConversationStarted(problem="the conversation could not be closed; nothing changed"),
            replay=False,
        )
        return

    # No ``await`` between the last check above and this call, so no turn can start in the middle
    # of them — the same atomicity argument ``TurnRuntime.submit`` makes about ``self._active``,
    # applied here. The guard is that argument written down rather than trusted.
    if not runtime.start_new_conversation():  # pragma: no cover - see the note above
        log.warning("a turn started while the conversation was being closed")

    log.info(
        "conversation %s closed (%d message(s) kept for consolidation, %d scratch file(s) removed"
        "); writing to %s%s",
        boundary.closed_conversation_id,
        boundary.closed_messages,
        boundary.scratch_removed,
        boundary.conversation_id,
        " — a running turn was stopped with it" if cancelled else "",
    )
    if boundary.scratch_left:
        # Named by path, because a file this build could not remove is a file somebody now has to
        # find by hand — the same rule the history panel's delete applies to a copy that will not
        # unlink. The conversation itself is closed either way.
        log.warning(
            "conversation %s ended, but %d scratch file(s) would not unlink: %s",
            boundary.closed_conversation_id,
            len(boundary.scratch_left),
            ", ".join(boundary.scratch_left[:5]),
        )
    bus.publish(
        "conversation.started",
        ConversationStarted(
            conversation_id=boundary.conversation_id,
            closed_conversation_id=boundary.closed_conversation_id,
            closed_messages=boundary.closed_messages,
            cancelled_turn=cancelled,
        ),
        replay=False,
    )


def _answer_dream(
    command: AnyCommand, bus: EventBus, dream: DreamScheduler | None, memory: MemoryStore | None
) -> None:
    """Act on a dream command and repaint every client's journal.

    A fresh ``dream.state`` frame rather than an acknowledgement, for the same reason the
    memory explorer gets one: two windows can be open, a run can change rows the other window
    is looking at, and a snapshot cannot go stale the way a delta can. A build with no dream
    layer answers with the reason instead of ignoring the click.

    What no command here can do is write a memory the user has not looked at. ``dream.run``
    defaults to a dry run, and the only path from a proposal to a ``facts`` row is a person
    accepting it — or ``[dream].auto_commit``, which is restart-required and says so in the
    settings panel (SECURITY.md §3).
    """
    if dream is None:
        bus.publish(
            "dream.state",
            DreamSurface(problem="this build has no dream layer"),
            replay=False,
        )
        return

    if command.type == "dream.run":
        # Spawned, not awaited: a real run can take minutes of model calls, and a socket that
        # stopped reading the transcript while one was running would be a UI that froze because
        # someone pressed "run now". The journal learns about it from dream.state and
        # dream.progress, which is also how a second window sees the same run.
        _spawn(dream.run_now(dry_run=command.dry_run), bus=bus, command_type=command.type)
        return

    if command.type == "dream.cancel":
        if not dream.cancel(command.job_id):
            log.info(
                "dream.cancel named %s, which is not the job this process is running",
                command.job_id,
            )
        bus.publish("dream.state", dream.surface(), replay=False)
        return

    if command.type == "dream.decide":
        _decide_proposal(command.proposal_id, command.decision, bus, dream, memory)
        return

    bus.publish("dream.state", dream.surface(), replay=False)


def _answer_jobs(command: AnyCommand, bus: EventBus, jobs: JobScheduler | None) -> None:
    """Act on a job command and repaint every client's panel.

    A fresh ``jobs.state`` frame rather than an acknowledgement, for the same reason the memory
    explorer and the journal get one: two windows can be open, a run can change rows the other
    window is looking at, and a snapshot cannot go stale the way a delta can. The scheduler
    publishes a frame of its own on every mutation and every refusal — that is how "no job with
    that id" reaches the panel without a second channel — so the publish here is the one that
    covers the paths it does not: a create or an edit that worked, and a ``job.list`` that asked
    for nothing but a paint.

    What no command here can do is widen what a job may do. ``job.create`` writes a prompt and a
    schedule; the run that eventually starts gets the same tool registry and the same approval
    cards as a turn someone typed (SECURITY.md §3), and ``[jobs].enabled`` is refused by
    ``settings.py`` as restart-required rather than patched over a live process.
    """
    if jobs is None:
        bus.publish(
            "jobs.state",
            JobSurface(problem="this build has no job scheduler"),
            replay=False,
        )
        return

    if command.type == "job.create":
        jobs.create(
            name=command.name,
            base_prompt=command.base_prompt,
            recurring_prompt=command.recurring_prompt,
            start_at=command.start_at,
            frequency=command.frequency,
            every=command.every,
        )
    elif command.type == "job.update":
        # The absent fields are passed as ``None`` and dropped by the store, which is what keeps
        # this a patch: a stale window that still holds the old prompt cannot overwrite an edit a
        # fresher one just made. An empty ``recurring_prompt`` is *not* absent — it is the way the
        # panel says "go back to the base prompt every time".
        #
        # ``every`` is patched independently of ``frequency``, and the pair is what means anything:
        # a job the panel shows as "every 15 minutes" and whose unit is then moved to ``day``
        # becomes "every 15 days", because the count is the person's and was not the thing they
        # touched. The panel keeps the box visible for all six units for the same reason — a field
        # that only means something for two of them is a field that lies about the other four.
        jobs.update(
            command.job_id,
            name=command.name,
            base_prompt=command.base_prompt,
            recurring_prompt=command.recurring_prompt,
            frequency=command.frequency,
            every=command.every,
            start_at=command.start_at,
            enabled=command.enabled,
        )
    elif command.type == "job.delete":
        jobs.delete(command.job_id)
    elif command.type == "job.run":
        # Spawned, not awaited: a run is a model turn, and a socket that stopped reading the
        # transcript while one was running would be a UI that froze because someone pressed
        # "run now". The panel learns about it from ``jobs.state``, which is also how a second
        # window sees the same run.
        _spawn(jobs.run_now(command.job_id), bus=bus, command_type=command.type)
        return
    elif command.type == "job.cancel":
        _spawn(_cancel_job_run(jobs, command.run_id, bus), bus=bus, command_type=command.type)
        return

    bus.publish("jobs.state", jobs.surface(), replay=False)


async def _cancel_job_run(jobs: JobScheduler, run_id: str, bus: EventBus) -> None:
    """Stop a run in flight, and say so when the run was not this process's to stop.

    A cancel that matched nothing is logged rather than raised: the row it names may have
    finished a second ago, and a panel that shows "cancelled" over a run that completed on its
    own is a record that lied. The frame published afterwards carries whichever it was.
    """
    if not await jobs.cancel_run(run_id):
        log.info("job.cancel named run %s, which is not the run this process is running", run_id)
    bus.publish("jobs.state", jobs.surface(), replay=False)


def _answer_queue(command: AnyCommand, bus: EventBus, queue: QueueEngine | None) -> None:
    """Act on a queue command and repaint every client's panel (ADR-202).

    A fresh ``queue.state`` frame rather than an acknowledgement, for the reason every surface
    here is a snapshot: two windows can be open, one of them may have just cancelled a row the
    other is looking at, and the engine publishes its own frame on every mutation — so the
    publish here is the one that covers a ``queue.list`` that asked for nothing but a paint,
    and the problem a refused remove named.

    What no command here can do is widen what a worker may do. ``queue.add`` writes a prompt;
    the worker that eventually starts it gets the same tool registry and the same approval
    cards as a turn someone typed (SECURITY.md §3), and the seat ceiling is a settings row
    (``[jobs].queue_workers``, live through ``settings.py``), not something ``queue.*`` can
    raise.
    """
    if queue is None:
        bus.publish(
            "queue.state",
            QueueSurface(problem="this build has no conversation queue"),
            replay=False,
        )
        return

    problem = ""
    if command.type == "queue.add":
        queue.enqueue(command.prompt)
    elif command.type == "queue.cancel":
        # Spawned, not awaited: cancelling a running worker waits on nothing here, but the
        # handler stays shaped like the job cancel beside it — a stop is a turn event, and a
        # socket that blocked on one is a UI that froze.
        _spawn(_cancel_queue_job(queue, command.queue_id, bus), bus=bus, command_type=command.type)
        return
    elif command.type == "queue.remove":
        problem = queue.remove(command.queue_id)
        if problem:
            log.info("queue.remove %s: %s", command.queue_id, problem)

    surface = queue.surface()
    if problem:
        surface = surface.model_copy(update={"problem": problem})
    bus.publish("queue.state", surface, replay=False)


async def _cancel_queue_job(queue: QueueEngine, queue_id: str, bus: EventBus) -> None:
    """Stop one job, and say so when the row was not this process's to stop.

    The mirror of ``_cancel_job_run``'s restraint: a cancel that matched nothing is logged
    rather than rewritten — the row may have finished a second ago, and a panel that shows
    "cancelled" over a job that completed on its own is a record that lied.
    """
    if not await queue.cancel(queue_id):
        log.info("queue.cancel named %s, which is not a row this process can stop", queue_id)
    bus.publish("queue.state", queue.surface(), replay=False)


def _answer_skills(command: AnyCommand, bus: EventBus, skills: SkillsService | None) -> None:
    """Act on a skill command and repaint every client's panel.

    A fresh ``skills.state`` frame rather than an acknowledgement, for the reason every surface
    here is a snapshot (ADR-016): two windows can be open, and one of them may have just edited a
    file the other is showing. The service publishes its own frame on every mutation and every
    refusal, so what this function adds is the paint for a ``skill.list`` that asked for nothing
    else.

    What no command here can do is widen what the assistant may do. A skill is text that goes into
    a turn; the tool registry, the permission policy and the approval cards are not reachable from
    this path, and ``[skills].enabled`` is refused by ``settings.py`` as restart-required rather
    than patched over a live process. Confirming a proposal is a plain ``skill.create`` carrying
    the text the person was shown, which is what makes "I checked it before it was saved" a fact
    about the wire rather than a hope about the UI.

    The download commands (ADR-093) do not change that, and are the case where the rule earns
    itself: a skill fetched out of somebody else's repository arrives **switched off**, so the
    sequence that puts a stranger's instructions in front of the model is search, read the whole
    text in the row, press activate — three separate acts, each one the person's, and none of them a
    side effect of pressing install.
    """
    if skills is None:
        bus.publish(
            "skills.rejected",
            SkillsRejected(reason="this build has no skills layer"),
        )
        return

    if command.type == "skill.create":
        skills.create(
            name=command.name,
            prompt=command.prompt,
            summary=command.summary,
            source=command.source,
            conversation_id=command.conversation_id,
        )
    elif command.type == "skill.update":
        # Absent fields are passed as ``None`` and dropped by the store, which is what keeps this a
        # patch: a stale window still holding an old prompt cannot overwrite an edit a fresher one
        # just made. ``enabled`` is the activate switch, and it takes effect on the next turn.
        skills.update(
            command.skill_id,
            name=command.name,
            prompt=command.prompt,
            summary=command.summary,
            enabled=command.enabled,
        )
    elif command.type == "skill.delete":
        skills.delete(command.skill_id)
    elif command.type == "skill.distil":
        # A model call over the conversation, and one of the skill commands that is not synchronous.
        # It writes nothing: the answer is a proposal for the person to confirm or throw away.
        _spawn(skills.distil(command.note), bus=bus, command_type=command.type)
    elif command.type == "skill.search":
        # A keyword search of somebody else's index, answered off this handler for the same reason
        # distillation is. It writes nothing and activates nothing: what comes back is a list of
        # things a stranger published, which the panel shows with the publisher's name on it.
        _spawn(skills.search(command.query, command.owner), bus=bus, command_type=command.type)
    elif command.type == "skill.install":
        # The only path in this whole feature that runs another program. It is spawned because it
        # clones a repository, and it is bounded because a repository that does not exist never
        # answers at all (measured 2026-10-25). What it writes is a skill switched off.
        _spawn(skills.install(command.source, command.skill), bus=bus, command_type=command.type)
    elif command.type == "skill.update_source":
        # Re-fetch from the repository already recorded for that skill. Distinct from
        # ``skill.update``, which is the person editing their own text: this one replaces that text
        # with somebody else's newer one, and switches the skill off when it does.
        _spawn(skills.update_source(command.skill_id), bus=bus, command_type=command.type)
    else:
        # ``skill.list``. Re-reads the directory first, so a file added or edited outside the app
        # shows up without a restart — the files are the source of truth, not this process's memory.
        skills.list_skills()


def _parked_accept_sentence(proposal: Proposal) -> str:
    """Why an accept on a parked row is refused, in the words the drawer shows.

    The refusal has to be a sentence and not a silent no-op: the frame this returns on lands in
    ``DreamSurface.problem``, which ``DreamPanel`` paints, so a person who asked for something the
    journal will not do is told so in the window they asked it in. The two parked kinds get
    different sentences because they collided with different things — a stated memory, or the
    person's own earlier answer.
    """
    if proposal.status == "conflict":
        return (
            f"{proposal.id} is parked because it contradicts a memory you stated, and the journal"
            " will not write over your own words. If this is the sentence that is right, say it"
            " yourself, or correct the memory it collides with in the memory explorer."
        )
    return (
        f"{proposal.id} is parked because you already hold it, or already refused it — there is"
        " nothing here left to store. Keeping what you have closes the notice."
    )


def _decide_proposal(
    proposal_id: str,
    decision: str,
    bus: EventBus,
    dream: DreamScheduler,
    memory: MemoryStore | None,
) -> None:
    """Accept or reject one proposal, and repaint both the journal and the explorer.

    Accepting writes through ``MemoryStore.remember`` — the same contradiction rule, the same
    revision trail — with ``origin`` fixed to ``dream`` on the server. The wire cannot claim a
    proposal was something the user stated, and that is the whole point of keeping the
    provenance column out of reach: a user accepting a machine's inference is not the user
    having said it.

    A row the pipeline parked can be closed and cannot be accepted, for the reason spelled out at
    the branch below: the contradiction rule would retire the new fact the moment it was written,
    and a journal row reading ``accepted`` over a memory that is not active is a record of a thing
    that did not happen.
    """
    journal = dream.journal
    proposal = journal.get_proposal(proposal_id)
    if proposal is None:
        log.info("dream.decide named %s, which this build does not hold", proposal_id)
        bus.publish(
            "dream.state",
            dream.surface().model_copy(update={"problem": f"no proposal {proposal_id}"}),
            replay=False,
        )
        return
    if proposal.status not in OPEN_STATUSES:
        # A second click is not a second decision. The row already carries who decided it and
        # when; rewriting that would make the journal claim the user changed their mind about
        # something they only decided once.
        log.info("dream.decide: %s was already %s", proposal_id, proposal.status)
        bus.publish("dream.state", dream.surface(), replay=False)
        return
    if proposal.status != "pending":
        # The pipeline parked this row against something already held. A person can close the
        # notice — but not by accepting it. Writing this value would put an ``origin=dream`` fact
        # against a fact the person stated, and ``MemoryStore._open_conflict`` resolves exactly
        # that pair on the spot, *against the new fact*: the insert lands, the new row comes back
        # ``superseded``, the conflict closes itself as auto-resolved, and the journal reads
        # ``accepted`` over a memory that is not active. The panel offers no accept for a parked
        # row; this is the same refusal on the side that cannot be trusted to the interface.
        if decision == "accept":
            log.info(
                "dream.decide: %s is parked as %s, so no memory is written over it",
                proposal_id,
                proposal.status,
            )
            bus.publish(
                "dream.state",
                dream.surface().model_copy(update={"problem": _parked_accept_sentence(proposal)}),
                replay=False,
            )
            return
        journal.decide(
            proposal_id,
            status="rejected",
            actor="user",
            note=f"kept what is held (parked as {proposal.status})",
        )
        bus.publish("dream.state", dream.surface(), replay=False)
        return
    if decision == "reject":
        journal.decide(proposal_id, status="rejected", actor="user", note="rejected in the journal")
        bus.publish("dream.state", dream.surface(), replay=False)
        return
    if memory is None:
        bus.publish(
            "dream.state",
            dream.surface().model_copy(
                update={"problem": "this build has no memory layer, so nothing can be accepted"}
            ),
            replay=False,
        )
        return
    citation = proposal.evidence[0] if proposal.evidence else None
    if citation is not None and not journal.has_message(citation):
        # The record this proposal cited is not in the database. The memory is still what the
        # user accepted, and the proposal row keeps the ids it cited, so the citation is dropped
        # rather than letting a foreign key turn a journal click into a dead socket — the insert
        # would raise, and the frame that would have told the user why would never be sent.
        log.info(
            "dream.decide: %s cites message %d, which is no longer here — the memory is"
            " written without that citation",
            proposal_id,
            citation,
        )
        citation = None
    # One frame, for the reason the dream pipeline's commit stage states: the memory and the
    # decision that cites it are rows in two tables, and a journal left claiming a memory is
    # still waiting is a row the person can accept twice.
    with journal.unit():
        fact = memory.remember(
            value=proposal.value,
            kind=proposal.kind,
            origin="dream",
            subject=proposal.subject,
            predicate=proposal.predicate,
            source_message_id=citation,
            confidence=proposal.confidence,
            actor="user",
            reason=f"accepted dream proposal {proposal_id}",
        )
        journal.decide(proposal_id, status="accepted", actor="user", fact_id=fact.id)
    # Both frames, in both directions of the same act: the journal loses a row and the
    # explorer gains a memory. Repainting one and not the other leaves two windows agreeing
    # about nothing.
    bus.publish("dream.state", dream.surface(), replay=False)
    bus.publish("memory.state", memory.surface(), replay=False)


def _approval_surface(tools: ToolStack | None) -> ApprovalSurface | None:
    """The session grants this process is holding, or ``None`` when it has no approval layer.

    Read from the ledger rather than kept in a field beside it, so the list a window is shown is
    the list the gate is actually consulting — and so a grant can never be visible in the UI and
    absent from the decision, or the other way round. ``ApprovalSurface.of`` is the same mapping
    the gate uses when a grant lets a call through, which is what keeps the count on the bar
    moving with the calls rather than with the clicks.
    """
    if tools is None:
        return None
    return ApprovalSurface.of(tools.approvals.grants())


def _answer_approval(
    approval_id: str, decision: Decision, bus: EventBus, tools: ToolStack | None
) -> None:
    ledger: ApprovalLedger | None = tools.approvals if tools is not None else None
    if ledger is None:
        bus.publish(
            "approval.decided",
            ApprovalDecided(
                approval_id=approval_id, decision="deny", resolved=False
            ),
        )
        log.warning("approval %s refused: this build has no tool stack", approval_id)
        return
    resolved = ledger.decide(approval_id, decision)
    bus.publish(
        "approval.decided",
        # The card itself resolved to "allow" either way; what ``allow_session`` *additionally*
        # did is the grant, and that is the frame below. A card that reported "session" as its
        # own outcome would read as though this one call were still being paid for.
        ApprovalDecided(
            approval_id=approval_id,
            decision="allow" if decision.startswith("allow") else "deny",
            resolved=resolved,
        ),
        # Buffered, unlike the surface below, and the reason is the frame above it. The request that
        # opened the card *is* buffered, so a reconnect replays the question; if the frame that
        # closed it is not replayed with it, the window paints a card with live buttons over a call
        # the backend stopped waiting for — and keeps it there until the deadline runs out. That is
        # the one drawing ``ApprovalCard`` promises not to make. A decision is history of one call,
        # like ``tool.finished``, and is replayed like it; the gate's *standing* answer is the
        # surface, and that one is not.
    )
    if decision == "allow_session":
        # Published whether or not this id was still pending. A decision that resolved nothing
        # granted nothing — ``decide`` refuses an unknown id before it looks at the answer — and
        # repainting the unchanged list is the honest way to show that.
        bus.publish("approvals.state", _approval_surface(tools) or ApprovalSurface(), replay=False)


def _revoke_approval_grant(tool: str, bus: EventBus, tools: ToolStack | None) -> None:
    """Take a session grant back, then repaint every window's list from what is left.

    The answer is the whole surface rather than an acknowledgement, for the reason every other
    surface is a surface: two windows can be open, and a grant revoked in one must be gone from
    the other's panel rather than greyed out in it.
    """
    if tools is None:
        log.warning("grant revoke for %s refused: this build has no tool stack", tool)
        return
    if not tools.approvals.revoke(tool):
        # Not an error to the user: the panel is showing what the process holds, and this is the
        # frame that says so. It is worth a log line, because a name that is not in the list
        # usually means a second window revoked it a moment before.
        log.info("no session grant named %s to revoke", tool)
    bus.publish("approvals.state", _approval_surface(tools) or ApprovalSurface(), replay=False)


def _answer_memory(command: AnyCommand, bus: EventBus, memory: MemoryStore | None) -> None:
    """Act on a memory command and repaint every client's explorer.

    The answer is a fresh ``memory.state`` frame rather than an acknowledgement of the single
    change: two windows can be open, a contradiction can change a row the other window is
    looking at, and a snapshot cannot go stale in the way a delta can. A build with no memory
    layer answers with the reason instead of ignoring the click.
    """
    if memory is None:
        bus.publish(
            "memory.state",
            MemorySurface(problem="this build has no memory layer"),
            replay=False,
        )
        return
    query = ""
    if command.type == "memory.list":
        query = command.query
    elif command.type == "memory.remember":
        # origin is fixed here, not taken from the wire: a client that could label its own
        # input "the model inferred this" would put the lie in the provenance column.
        # subject/predicate do come from the wire — they say what the note is about, and
        # without them the contradiction rule has nothing to match on.
        memory.remember(
            value=command.value,
            kind=command.kind,
            origin="user",
            subject=command.subject,
            predicate=command.predicate,
            actor="user",
        )
    elif command.type == "memory.correct":
        if not memory.correct(command.fact_id, value=command.value, actor="user"):
            log.info("memory.correct named %s, which this build does not hold", command.fact_id)
    elif command.type == "memory.forget":
        if not memory.forget(command.fact_id, actor="user"):
            log.info("memory.forget named %s, which this build does not hold", command.fact_id)
    elif command.type == "memory.resolve":
        memory.resolve_conflict(
            command.conflict_id,
            keep=command.keep_fact_id,
            resolution=command.resolution or "resolved by the user",
            actor="user",
        )
    bus.publish("memory.state", memory.surface(query), replay=False)


def _answer_history(
    command: AnyCommand,
    bus: EventBus,
    conversations: ConversationStore | None,
    exports_dir: Path | None,
) -> None:
    """Act on a history command and repaint every window's list.

    The same shape as :func:`_answer_memory`, for the same reason: two windows can be open, and the
    one that did not press the button is entitled to see the row disappear. What a delete or an
    export did rides on that snapshot as ``notice``/``problem`` rather than in an acknowledgement of
    its own, because an acknowledgement can arrive for a list the panel stopped showing — a sentence
    about a conversation nobody is looking at is a sentence about nothing.

    The page the panel asked for is echoed back rather than reset, which is why the mutation
    commands carry ``limit``/``offset``: a delete on the third page should repaint the third page
    with the sentence, not page one.
    """
    if conversations is None:
        bus.publish(
            "history.state",
            HistorySurface(problem="this build has no conversation store"),
            replay=False,
        )
        return
    limit, offset = 50, 0
    notice = ""
    problem = ""
    if command.type == "history.list":
        limit, offset = command.limit, command.offset
    elif command.type == "history.delete":
        gone = conversations.delete_conversation(command.conversation_id)
        limit, offset = command.limit, command.offset
        problem = gone.problem
        if not problem:
            took = [f"{gone.messages} message(s)"]
            if gone.attachments:
                took.append(f"{gone.attachments} attached file(s)")
            if gone.episodes:
                took.append(
                    f"{gone.episodes} episode(s) the overnight pass had not finished with"
                )
            if gone.scratch_files:
                took.append(f"{gone.scratch_files} browser scratch file(s)")
            notice = "deleted " + (
                took[0] if len(took) == 1 else ", ".join(took[:-1]) + " and " + took[-1]
            )
            # The rows are gone and some file is not, which is a half-delete. It goes in
            # ``problem``, not ``notice``: the person has to be able to find what is still on
            # this machine, and a leftover copy under the data directory is exactly what
            # SECURITY.md §6 promised would not be there. The two kinds are named apart, because
            # "your photograph is still here" and "a page dump is still here" are different things
            # to go and look for.
            half_deleted: list[str] = []
            if gone.files_left:
                one = len(gone.files_left) == 1
                half_deleted.append(
                    f"the rows are gone, but {'this' if one else 'these'} attached"
                    f" {'copy' if one else 'copies'} could not be removed: "
                    + ", ".join(gone.files_left)
                )
            if gone.scratch_left:
                one = len(gone.scratch_left) == 1
                half_deleted.append(
                    f"{'this' if one else 'these'} browser scratch "
                    f"{'file' if one else 'files'} could not be removed: "
                    + ", ".join(gone.scratch_left)
                )
            if half_deleted:
                problem = "; ".join(half_deleted)
    elif command.type == "history.export":
        limit, offset = command.limit, command.offset
        if exports_dir is None:
            problem = "this build has no exports directory, so nothing was written"
        else:
            written = conversations.export_markdown(command.conversation_id, exports_dir)
            problem = written.problem
            if not problem:
                notice = f"wrote {written.messages} message(s) to {written.path}"
                if written.truncated:
                    notice += " — the conversation is longer than an export reads"
    else:
        # Unreachable from the dispatcher, which routes only ``history.*`` here. A return rather
        # than a fallthrough: answering a command this handler knows nothing about with a page
        # nobody asked for is the bug, not the fallback.
        return
    _publish_history_page(
        bus,
        conversations,
        exports_dir,
        limit=limit,
        offset=offset,
        notice=notice,
        problem=problem,
    )


def _publish_history_page(
    bus: EventBus,
    conversations: ConversationStore | None,
    exports_dir: Path | None,
    *,
    limit: int,
    offset: int,
    notice: str = "",
    problem: str = "",
) -> None:
    """Read one page back off the store and paint it, with whatever sentence belongs on it.

    Split out of :func:`_answer_history` because a load repaints this panel from a different
    handler: adopting a conversation changes which row says "this conversation" and which offers
    delete, and a panel left showing the old arrangement would offer to delete the conversation the
    person is now typing into — which the store refuses, but a refusal is not the same as a panel
    that was right.
    """
    if conversations is None:
        bus.publish(
            "history.state",
            HistorySurface(problem=problem or "this build has no conversation store"),
            replay=False,
        )
        return
    page = conversations.list_conversations(limit=limit, offset=offset)
    bus.publish(
        "history.state",
        HistorySurface(
            conversations=tuple(
                HistoryConversation(
                    id=row.id,
                    created_at=row.created_at,
                    updated_at=row.updated_at,
                    messages=row.messages,
                    snippet=row.snippet,
                    attachments=row.attachments,
                    episodes=row.episodes,
                    active=row.active,
                )
                for row in page.conversations
            ),
            total=page.total,
            limit=page.limit,
            offset=offset,
            exports_dir=str(exports_dir) if exports_dir is not None else "",
            notice=notice,
            problem=problem,
        ),
        replay=False,
    )


def _answer_security(
    # Narrower than ``_answer_history``'s ``AnyCommand``: this handler reads ``limit``/
    # ``offset`` off the command before its first branch, and the dispatcher's discriminant
    # check has already proved this member — saying so here is what lets mypy see the
    # attribute instead of the whole union.
    command: SecurityListCommand,
    bus: EventBus,
    security: SecurityStore | None,
    settings: SettingsService | None,
) -> None:
    """Read the journal and the gated calls, and paint BOTH halves from one window (ADR-194).

    One answer, not two frames, because the person's ask is one question — grants, and what
    ran on them — and the page that painted this page's grants against another page's calls
    would be answering a question nobody asked. The paging bounds are shared with the reads
    for the same reason.

    The window's horizon comes from the settings this process is using, never from the
    command: ``[permissions].journal_days`` is the person's decision about how much of the
    machine's trail is on screen, and a wire field for it would let a page decide that for
    itself. With no settings service in this build, the shipped default answers — the number
    lives in ``PermissionsConfig`` in ONE place, and this is its second reader, not a copy
    beside it. And per the person's fork (a) the window is a read bound: rows outside it are
    still in the file, they are simply outside what this frame claims to cover — which is
    what ``since`` on the surface is for, printed by the panel as its own scope sentence.
    """
    if security is None:
        bus.publish(
            "security.state",
            SecuritySurface(problem="this build has no grant journal"),
            replay=False,
        )
        return
    window_days = (
        settings.config.permissions.journal_days
        if settings is not None
        else PermissionsConfig().journal_days
    )
    since = security.window_start(window_days)
    journal = security.journal_page(limit=command.limit, offset=command.offset, since=since)
    calls = security.calls_page(limit=command.limit, offset=command.offset, since=since)
    # ADR-200's fourth list, read under the SAME horizon and paging bound as its siblings —
    # one question, one window, four lists.
    repeats = security.repeats_page(limit=command.limit, offset=command.offset, since=since)
    bus.publish(
        "security.state",
        SecuritySurface(
            events=tuple(
                SecurityGrantEvent(
                    id=row.id,
                    event=row.event,
                    tool=row.tool,
                    effect=row.effect,
                    created_at=row.created_at,
                )
                for row in journal.rows
            ),
            events_total=journal.total,
            calls=tuple(
                SecurityGatedCall(
                    id=row.id,
                    conversation_id=row.conversation_id,
                    turn_id=row.turn_id,
                    tool=row.tool,
                    server=row.server,
                    effect=row.effect,
                    args_summary=row.args_summary,
                    ok=row.ok,
                    approval=row.approval,
                    error=row.error,
                    created_at=row.created_at,
                )
                for row in calls.rows
            ),
            calls_total=calls.total,
            repeats=tuple(
                SecurityRepeatStop(
                    id=row.id,
                    conversation_id=row.conversation_id,
                    turn_id=row.turn_id,
                    tool=row.tool,
                    args_summary=row.args_summary,
                    repeats=row.repeats,
                    created_at=row.created_at,
                )
                for row in repeats.rows
            ),
            repeats_total=repeats.total,
            limit=command.limit,
            offset=command.offset,
            since=since,
        ),
        replay=False,
    )


async def _load_conversation(
    command: HistoryLoadCommand,
    runtime: ConversationLoadRuntime,
    conversations: ConversationStore | None,
    bus: EventBus,
    exports_dir: Path | None,
    *,
    tools: ToolStack | None = None,
    shell: ShellService | None = None,
) -> None:
    """The same one-boundary-per-press claim as :func:`_start_conversation`, in this frame's words.

    A ``history.load`` that lands while a ``conversation.new`` is still stopping its turn is
    the same double move wearing the other handler's clothes: both would move the store's
    append target, one under the other (A-minor, 2026-11-12 audit). The refused press gets
    the refusal shape this handler has always used for "nothing moved" - a ``problem`` on
    ``conversation.loaded`` AND the same sentence on the history page, so the panel repaints
    with the reason instead of keeping a layout that offered the press again.
    """
    if not _claim_boundary():
        log.info(
            "a conversation load arrived while a boundary was running; it moved nothing"
        )
        bus.publish(
            "conversation.loaded", ConversationLoaded(problem=_BOUNDARY_BUSY_LOAD), replay=False
        )
        _publish_history_page(
            bus,
            conversations,
            exports_dir,
            limit=command.limit,
            offset=command.offset,
            problem=_BOUNDARY_BUSY_LOAD,
        )
        return
    try:
        await _load_conversation_inner(
            command, runtime, conversations, bus, exports_dir, tools=tools, shell=shell
        )
    finally:
        _release_boundary()


async def _load_conversation_inner(
    command: HistoryLoadCommand,
    runtime: ConversationLoadRuntime,
    conversations: ConversationStore | None,
    bus: EventBus,
    exports_dir: Path | None,
    *,
    tools: ToolStack | None = None,
    shell: ShellService | None = None,
) -> None:
    """Adopt a stored conversation as the one being written to, and repaint every window.

    The other half of :func:`_start_conversation`, and it borrows that function's care about order,
    because the hazard is identical: ``_record`` files an exchange under whatever conversation is
    current when the turn *finishes*, so a load that moved the append target mid-turn would file the
    conversation being left's last answer into the one being loaded. Hence:

    1. ask the store whether this conversation can be adopted **before** stopping anything — an
       answer destroyed for a load that was then refused is an answer nobody asked to lose;
    2. answer every open approval question as a refusal, then cancel the turn and **wait** for it;
    3. stop every command still running on this machine, last, for the reason
       ``_start_conversation`` gives;
    4. move the store, then replace the runtime's in-memory history with the loaded conversation's
       own rows, read back out of the store rather than from anything the window holds.

    Nothing between step 3 and step 4 is awaited, which is the same atomicity argument
    ``_start_conversation`` makes. That argument only holds if a turn that started during the
    awaits of steps 2-3 is turned away before step 4 begins, and since the 2026-11-12 audit
    this function makes that check too, with its sibling's refusal sentence — the claim used
    to deny the very window the sibling's guard exists for.

    Two frames answer one click, and both are needed. ``conversation.loaded`` carries the loaded
    conversation's rows to every window — there is no command that asks for a transcript, so a
    window cannot go and fetch them itself — and ``history.state`` repaints the panel, whose row for
    this conversation has to stop offering delete and start saying "this conversation". A panel that
    kept showing the old arrangement would offer to delete the conversation the person is now typing
    into.
    """

    def refuse(problem: str) -> None:
        bus.publish("conversation.loaded", ConversationLoaded(problem=problem), replay=False)
        _publish_history_page(
            bus,
            conversations,
            exports_dir,
            limit=command.limit,
            offset=command.offset,
            problem=problem,
        )

    if conversations is None:
        refuse("this build has no conversation store")
        return

    problem = conversations.load_refusal(command.conversation_id)
    if problem:
        refuse(problem)
        return

    cancelled = False
    turn_id = runtime.active_turn_id
    if turn_id is not None:
        cancelled = True
        log.info(
            "conversation %s was loaded while turn %s was running — stopping it first",
            command.conversation_id,
            turn_id,
        )
        if tools is not None:
            tools.approvals.cancel_all("an older conversation was loaded")
        if not await runtime.cancel_and_settle(turn_id, reason="user"):
            log.warning(
                "turn %s did not settle, so conversation %s was not loaded",
                turn_id,
                command.conversation_id,
            )
            refuse(
                "the running turn was stopped but did not finish in time, so the conversation was "
                "left as it was. Try again."
            )
            return
        if shell is not None:
            await asyncio.to_thread(shell.stop_running, "an older conversation was loaded")
        if runtime.active_turn_id is not None:
            # (A3, 2026-11-12 audit) The guard this function's docstring has always claimed but
            # never held, borrowed from :func:`_start_conversation`, which has stood on it since
            # 2026-10-16: a second window can start a turn during any await above. Saying no
            # HERE is the last honest chance - the store has not been touched yet, so the
            # conversation is still intact. Pressing on moved the append target first and let
            # the runtime refuse the history swap afterwards, filing the new turn's exchange
            # into the freshly loaded conversation: the exact hazard step 1 exists to prevent.
            # The sentence is the sibling's word for word: the same race answers the same way
            # at either boundary.
            log.warning(
                "a new turn started while conversation %s was being loaded, so it was not loaded",
                command.conversation_id,
            )
            refuse(
                "a new turn started while the running one was being stopped, so the "
                "conversation was left as it was. Stop that turn and try again."
            )
            return

    loaded = conversations.load_conversation(command.conversation_id)
    if loaded.problem:
        # The situation moved while the turn was being stopped — a second window deleted or adopted
        # this conversation first. Nothing here changed, and the sentence says which.
        refuse(loaded.problem)
        return

    history = conversations.history_for_model(DEFAULT_HISTORY_LIMIT)
    if not runtime.load_history(history):  # pragma: no cover - see the atomicity note above
        log.warning(
            "a turn started while conversation %s was being loaded", command.conversation_id
        )

    transcript = conversations.transcript_payload()
    log.info(
        "conversation %s adopted (%d message(s) in it, %d reaching the model)%s",
        command.conversation_id,
        loaded.messages,
        len(history),
        " — a running turn was stopped with it" if cancelled else "",
    )
    bus.publish(
        "conversation.loaded",
        ConversationLoaded(
            conversation_id=transcript.conversation_id,
            messages=transcript.messages,
            # The conversation being adopted brought its own activity with it, or the window would
            # be looking at a thread whose history it cannot show (ADR-111).
            tool_calls=transcript.tool_calls,
            truncated=transcript.truncated,
            loaded_messages=loaded.messages,
            cancelled_turn=cancelled,
        ),
        replay=False,
    )
    _publish_history_page(
        bus,
        conversations,
        exports_dir,
        limit=command.limit,
        offset=command.offset,
        notice=(
            f"opened {command.conversation_id} — {loaded.messages} message(s) in it, and the most "
            f"recent {len(history)} of them are what the next answer is told. The conversation you "
            "were in is kept and can be opened again."
        ),
    )


async def _rehead_browser(
    browser: BrowserSession, mcp: BrowserRelauncher, *, dismissed: bool
) -> None:
    """Relaunch the browser server so the head/headless switch is true of the *running* one.

    The switch is live for the shell because a console is decided per command. For the browser it
    is live only through a relaunch, because a Playwright MCP server decides headedness when it
    launches the browser (ADR-035). When a relaunch is not possible the session is told *why*, in
    a field the panel shows, rather than left believing a switch that did nothing.

    A row the person removed from the server panel is not relaunched either (ADR-081). The removal
    is a decision this build holds in its own file, and this is the one path that hands a browser
    command line to the hub mid-session — a relaunch here would start a server the panel has
    stopped listing, which is the exact state a removal exists to prevent. The hub still remembers
    the command line after the stop, so the check has to come before ``spec_for``.

    ``dismissed`` carries no default. A caller that forgets it is the failure this check exists
    for, and a required keyword argument is the difference between that being a crash and its being
    a browser server running behind a panel that stopped naming it.
    """
    if dismissed:
        browser.mark_pending(
            f"the {BROWSER_SERVER} row was removed from the server panel, so the head switch does "
            "not start it again — bring the row back there first"
        )
        return
    spec = mcp.spec_for(BROWSER_SERVER)
    if spec is None:
        browser.mark_pending(
            "the browser server is not running, so the next one will start "
            + ("with visible windows" if browser.wanted else "headless")
        )
        return
    if spec.source != "browser":
        browser.mark_pending(
            f"the {BROWSER_SERVER} server was defined by you rather than by this build, so the "
            "head/headless switch does not relaunch it — put --headless in its arguments, or "
            "remove your definition and let this build start the browser it measured"
        )
        return
    relaunch = browser.probe_for(browser.wanted).server_spec()
    if relaunch is None:  # pragma: no cover - a running server proves a spec was buildable
        browser.mark_pending("this build can no longer assemble a browser command line")
        return
    problem = await mcp.restart(relaunch)
    if problem:
        log.warning("browser: the relaunch did not come back — %s", problem)
        browser.mark_pending(f"the browser server could not be restarted: {problem}")
        return
    browser.mark_launched(headed=browser.wanted)


async def _answer_mcp(
    command: AnyCommand,
    bus: EventBus,
    mcp: ServerController | None,
    store: McpServerStore | None,
    surface: Callable[[str], McpSurface] | None,
    catalog: RegistryCatalog | None = None,
    browser: BrowserSession | None = None,
    settings: SettingsService | None = None,
    bundles_dir: Path | None = None,
) -> None:
    """Add, remove, enable, limit, dismiss, update or list a tool server this build knows about
    (ADR-036), ask the public registry for one that is not there yet (ADR-082), move one row's
    package to the newest release its index names (ADR-088), stage the two permission entries one
    code-execution tool needs (ADR-108), or unpack an MCP Bundle into a row of its own (ADR-154).

    Every branch repaints the whole panel afterwards, success or refusal: a list that only
    refreshes on success is a list that hides the reason something did not work. The search is the
    one exception — it changes nothing, so it answers with its own frame and leaves the panel alone.

    Nothing here reaches anyone else's configuration. ``~/.claude.json`` and ``.mcp.json`` stay
    read-only, which is the rule ``mcp/discovery.py`` has carried since ADR-022 — this writes
    Maximus's own file, and that is the whole difference between "add a server" and "grant
    privilege through someone else's grant".
    """

    def paint(applied: str) -> None:
        if surface is not None:
            # ``replay=False`` because this is a snapshot of the definitions file, not history:
            # a reconnect gets the current one from ``session.hello``, and an older copy from the
            # buffer would paint over it. The bus refuses to hold this type either way.
            bus.publish("mcp.servers", surface(applied), replay=False)

    def refuse(reason: str, fields: tuple[str, ...] = ()) -> None:
        log.warning("mcp command %s refused: %s", command.type, reason)
        bus.publish("mcp.rejected", McpRejected(reason=reason, fields=fields), replay=False)
        paint("")

    if command.type == "mcp.search":
        # Ahead of the "nothing to paint" guard on purpose: a search writes nothing and needs no
        # definitions file, so the only thing a build without the lookup can honestly answer is the
        # frame that says it has no lookup.
        await _search_registry(command, bus, catalog, store)
        return
    if command.type == "mcp.grant_tool":
        # Also ahead of that guard, and for a different reason: a grant writes this app's *settings*
        # file, not its definitions file. A build that inherited every server from someone else's
        # configuration has no definitions of its own to change and still has a permission table of
        # its own to stage, and the row it is refusing is a row it is listing.
        _grant_tool(command, bus, settings, paint, refuse, surface)
        return
    if command.type == "mcp.set_classify":
        # Ahead of the same guard for the same reason: the tier rides the settings file, and the
        # row it names is a row this process is already listing (ADR-157).
        _set_classify(command, bus, settings, paint, refuse, surface)
        return
    if store is None and surface is None:
        # Nothing to paint and nothing to change. Answering is still required: a click that
        # produces no frame at all is indistinguishable from a dropped connection.
        refuse("this build has no tool-server definitions of its own")
        return
    if command.type == "mcp.list":
        paint("")
        return
    if store is None:
        refuse("this build has no tool-server definitions of its own to change")
        return

    if command.type == "mcp.add":
        entry = OwnServer(
            name=command.name,
            command=command.command,
            args=tuple(command.args),
            env=dict(command.env),
            enabled=True,
            note=command.note,
            transport=command.transport,
            url=command.url,
            headers=dict(command.headers),
        )
        try:
            store.add(entry)
        except McpStoreError as exc:
            refuse(exc.message, exc.fields)
            return
        if mcp is None:
            # Written, not started: this process has no tool servers at all, and saying so is the
            # difference between a saved definition and a claimed one.
            paint("restart")
            return
        # The problem line is not logged here: ``McpHub.start_server`` logs it where the start
        # failed, and the row's own status carries the same sentence to the panel. Repeating it from
        # the handler is how one failed server ends up in the log twice, at two levels.
        await mcp.start_one(entry.spec())
        paint("live")
        return

    if command.type == "mcp.install_bundle":
        await _install_bundle(command, store, mcp, bundles_dir, paint, refuse)
        return

    if command.type == "mcp.remove":
        try:
            removed = store.remove(command.name)
        except McpStoreError as exc:
            refuse(exc.message, exc.fields)
            return
        if mcp is not None:
            await mcp.stop(removed.name, reason="removed from the server panel")
        # ADR-154: a row an install wrote also unpacked a tree, and the stop above is what makes
        # deleting it safe — the process that had its files open is shut before the files go. The
        # helper only ever deletes inside ``bundles_dir``, and only when no kept row still names
        # the tree, so a hand-written row pointing anywhere retires nothing (see its docstring).
        if bundles_dir is not None:
            retired = await asyncio.to_thread(
                retire_bundle_trees, removed, store.entries(), bundles_dir
            )
            for tree in retired:
                log.info(
                    "mcp bundle: removed row %s took its unpacked tree with it: %s",
                    removed.name,
                    tree,
                )
        paint("live")
        return

    if command.type == "mcp.set_enabled":
        await _switch_server(command, store, mcp, paint, refuse, surface)
        return

    if command.type == "mcp.set_limits":
        _limit_server(command, store, mcp, paint, refuse)
        return

    if command.type == "mcp.set_dismissed":
        await _dismiss_server(command, store, mcp, paint, refuse, surface)
        return

    if command.type == "mcp.set_tool_enabled":
        await _switch_tool(command, store, mcp, paint, refuse, surface)
        return

    if command.type == "mcp.set_head":
        _set_head(command, store, mcp, paint, refuse, surface)
        return

    if command.type == "mcp.update":
        await _update_server(command, bus, store, mcp, browser, paint)
        return


async def _install_bundle(
    command: McpInstallBundleCommand,
    store: McpServerStore,
    mcp: ServerController | None,
    bundles_dir: Path | None,
    paint: Callable[[str], None],
    refuse: Callable[[str, tuple[str, ...]], None],
) -> None:
    """Answer ``mcp.install_bundle``: one ``.mcpb`` file in, one ordinary pinned row out (ADR-154).

    Every judgement — what the manifest means, which members may be written, which runtime the
    server needs, what the interpolation tokens expand to — lives in ``mcp/bundles.py``, and this
    function only joins it to the surfaces: read the bytes from wherever the command pointed, hand
    them over off the socket's own thread (a bundle is up to hundreds of megabytes of decompression,
    and a reading loop held open on it stops seeing the cancel someone might send), write the row,
    start it. The row is then a row like any other: the pin rule, the tool classification rules and
    the remove path all apply to it unchanged, which is the entire point of landing a bundle as a
    ``ServerEntry`` rather than inventing a second kind of server.

    The unpacked tree and the row are one decision. If the store refuses — a taken name, a bad
    name — the tree is deleted before the refusal is published: a directory of third-party code with
    no row pointing at it is exactly the half-installed state the module header refuses to leave
    behind, and the person pressing the button should get "not installed" in full.
    """
    if bundles_dir is None:
        refuse("this build has no bundle directory wired in — nothing can be installed", ("path",))
        return
    if command.url:
        # The digest comparison inside ``fetch_bundle`` is the registry's own integrity claim,
        # read off the search hit this click came from. It is not trust — the module header says
        # why — but a file that is not the bytes the registry named is not the file the person
        # agreed to install either.
        data, problem = await asyncio.to_thread(fetch_bundle, command.url, command.sha256)
        if problem:
            refuse(problem, ("url",))
            return
    else:
        # Sized before it is read, so the cap is a refusal and not an out-of-memory.
        path = Path(command.path)
        try:
            stat = await asyncio.to_thread(path.stat)
        except OSError:
            refuse(f"the bundle file {command.path!r} could not be read", ("path",))
            return
        if stat.st_size > MAX_BUNDLE_BYTES:
            refuse(
                f"a bundle of {stat.st_size} bytes is over this build's "
                f"{MAX_BUNDLE_BYTES}-byte cap",
                ("path",),
            )
            return
        try:
            data = await asyncio.to_thread(path.read_bytes)
        except OSError:
            refuse(f"the bundle file {command.path!r} could not be read", ("path",))
            return
    row, problem = await asyncio.to_thread(
        install_bundle, data, bundles_dir=bundles_dir, supplied_config=command.config
    )
    if row is None:
        refuse(problem, ())
        return
    entry = OwnServer(
        name=row.name,
        command=row.command,
        args=row.args,
        env=dict(row.env),
        enabled=True,
        note=row.note,
    )
    try:
        store.add(entry)
    except McpStoreError as exc:
        shutil.rmtree(row.unpacked, ignore_errors=True)
        refuse(exc.message, exc.fields)
        return
    # One log line per install, because what landed is third-party code from a file someone
    # picked, and "a server named X appeared in the definitions" has to be traceable to the
    # bundle and the signature state that produced it. "signed, not verified" is the whole
    # sentence the format allows this build to say; see the module header of ``mcp/bundles.py``.
    log.info(
        "mcp bundle: installed %s (%s@%s, %s, %s)",
        row.name,
        row.manifest_name,
        row.manifest_version,
        row.server_type,
        "signed, not verified" if row.signed else "unsigned",
    )
    if mcp is not None:
        await mcp.start_one(entry.spec())
    paint("live")


def _browser_packages(runtime: BrowserRuntime | None) -> tuple[InstalledPackage, ...]:
    """Which npm packages the built-in browser row runs, as this machine's install says (ADR-088).

    The CLI only when the machine has one: ``find_runtime`` looks for it rather than assuming it,
    and an update must not install a package this build has never seen here.
    """
    if runtime is None:
        return ()
    found = [InstalledPackage(name=MCP_PACKAGE, version=runtime.version or "")]
    if runtime.cli_version:
        found.append(InstalledPackage(name=CLI_PACKAGE, version=runtime.cli_version))
    return tuple(found)


async def _update_server(
    command: McpUpdateCommand,
    bus: EventBus,
    store: McpServerStore,
    mcp: ServerController | None,
    browser: BrowserSession | None,
    paint: Callable[[str], None],
) -> None:
    """Answer ``mcp.update``: ask the package index about one row, and take what it names (ADR-088).

    Two kinds of row and two very different writes, which is why the decision itself lives in
    ``mcp/update.py`` and this function only joins it to the surfaces:

    * a definition this build owns has one argument of its command line rewritten in its own file,
      and its server restarted with it;
    * the built-in browser row has no definition to rewrite, so the write is an ``npm install`` into
      the package tree its entry point was read out of — the one place in this build where a panel
      button runs a package installer. Its guards (an entry the person pointed at themselves, a tree
      that is not an npm project, no npm on the machine) are in that module, and each answers with a
      sentence rather than a fallback.

    The answer is one ``mcp.update`` frame, published unreplayed like ``mcp.catalog``: it reports
    one lookup at one moment, and a window that connects later should not be shown that another
    window pressed a button twenty minutes ago. The panel repaints either way, because the row has
    to show
    the command line that is true now — the frame is the *why*, and the only place the version the
    index named is ever written down.
    """
    name = command.name
    if name == BROWSER_SERVER:
        runtime = browser.probe.runtime if browser is not None else None
        result = await update_browser(
            name,
            store=store,
            mcp=mcp,
            row=BrowserRow(
                entry=runtime.entry if runtime is not None else "",
                source=runtime.source if runtime is not None else "",
                packages=_browser_packages(runtime),
            ),
        )
    else:
        result = await update_server(name, store=store, mcp=mcp)

    if result.outcome == UPDATED and name == BROWSER_SERVER and browser is not None:
        # The versions the browser row shows are a measurement of files on disk, and the install has
        # just changed those files. Re-read them before the repaint, so the panel never names a
        # version that is no longer there.
        installed = browser.probe.runtime
        if installed is not None:
            browser.adopt_runtime(refresh_runtime(installed))

    bus.publish(
        "mcp.update",
        McpUpdate(
            name=result.name,
            package=result.package,
            latest=result.latest,
            outcome=result.outcome,
            detail=result.detail,
            applied=result.applied,
            index=result.index,
            took_ms=result.took_ms,
        ),
        replay=False,
    )
    paint(result.applied)


async def _search_registry(
    command: McpSearchCommand,
    bus: EventBus,
    catalog: RegistryCatalog | None,
    store: McpServerStore | None,
) -> None:
    """Ask the public MCP registry, and answer the click with what it said — including nothing.

    Published with ``replay=False`` and with no panel repaint: this reports one lookup at one
    moment, not a condition this process holds, and a window that connects later should not be
    shown someone else's search results.

    Nothing is written here, and that is the whole design. The frame carries a *draft* for the add
    form; the write is still ``mcp.add``, with its pin rule, its name rule and its reserved-name
    rule intact, and the tools whatever gets added stay unclassified until each name is classified
    by hand.
    """
    if catalog is None:
        bus.publish(
            "mcp.catalog",
            McpCatalog(
                query=command.query,
                error="unavailable",
                detail="this build has no registry lookup wired in",
            ),
            replay=False,
        )
        return
    # Read from the store at call time, not cached with the answer: whether ``docs-mcp`` is a free
    # name is a fact about this machine right now, not a fact about the registry ten minutes ago.
    known = [entry.name for entry in store.entries()] if store is not None else []
    result = await catalog.lookup(command.query, known_names=known)
    log.info(
        "mcp registry: %r -> %s entries, %s servers, %s shown, %s not shown (%s ms%s)",
        result.query,
        result.seen,
        result.distinct,
        result.shown,
        result.capped,
        result.took_ms,
        f", error {result.error}" if result.error else "",
    )
    bus.publish("mcp.catalog", _catalog_frame(result), replay=False)


def _catalog_frame(result: CatalogResult) -> McpCatalog:
    """One lookup's answer, in the shape the socket sends."""
    return McpCatalog(
        query=result.query,
        hits=tuple(
            McpCatalogHit(
                registry_name=hit.registry_name,
                title=hit.title,
                version=hit.version,
                description=hit.description,
                status=hit.status,
                repository=hit.repository,
                registry_type=hit.registry_type,
                identifier=hit.identifier,
                server_name=hit.server_name,
                command=hit.command,
                args=hit.args,
                transport=hit.transport,
                url=hit.url,
                bundle_url=hit.bundle_url,
                bundle_sha256=hit.bundle_sha256,
                env=tuple(
                    McpCatalogEnv(
                        name=item.name,
                        required=item.required,
                        secret=item.secret,
                        description=item.description,
                        default=item.default,
                    )
                    for item in hit.env
                ),
                needs=hit.needs,
                note=hit.note,
                problem=hit.problem,
                name_taken=hit.name_taken,
            )
            for hit in result.hits
        ),
        error=result.error,
        detail=result.detail,
        took_ms=result.took_ms,
        seen=result.seen,
        distinct=result.distinct,
        dropped=result.dropped,
        shown=result.shown,
        # Carried, not derived at the far end: the panel receives the truncated list and has no way
        # to know how many survivors the cap cut. Measured on 2026-11-01 in a real window — the
        # browser probe searched ``playwright`` and the panel painted "70 entries · 14 servers · 0
        # this build can neither start nor dial · 12 shown" and stopped there, because this line was
        # missing and the frame answered with the default ``0``. 14 is not 0 + 12. A component test
        # handed a fixture cannot catch that; only the frame can, which is what the ws test named
        # ``test_the_frame_carries_the_count_of_what_the_cap_cut`` is for.
        capped=result.capped,
        age_s=result.age_s,
    )


async def _start_process(mcp: ServerController, name: str, spec: ServerSpec) -> None:
    """Start one server's process, and turn a failure into a log line rather than an exception.

    The definition is already in the file by the time this runs, so failing to start the process
    must not cost the repaint. Measured on this machine on 2026-10-20: the owner task had been
    killed by an earlier restart, this call raised, the command handler raised with it, and the
    panel went on painting a server as enabled with its veto already written to disk.
    """
    try:
        await mcp.start_one(spec)
    except Exception as exc:  # the owner task can be gone; the decision is still in the file
        # This one is this function's own to say: the hub never got as far as starting anything,
        # so nothing else in the process knows the attempt happened. A *problem line* is different
        # — the hub logged that where the start failed, and the row's status carries it to the
        # panel, so repeating it here is the second entry a person reads as two failures.
        log.warning("mcp: could not start %s: %s", name, exc)


async def _stop_process(
    mcp: ServerController, name: str, *, reason: str = "switched off in the server panel"
) -> None:
    """Close one server's process, with the same rule: the decision outlives the attempt.

    The reason is what the log says why it closed, and the two reasons are different decisions: a
    server switched off is still in the panel, and a server removed is not. A log line that says
    "switched off" about a row that has vanished is a line that sends the next reading looking in
    the wrong file.
    """
    try:
        await mcp.stop(name, reason=reason)
    except Exception as exc:
        log.warning("mcp: could not stop %s: %s", name, exc)


async def _switch_server(
    command: McpSetEnabledCommand,
    store: McpServerStore,
    mcp: ServerController | None,
    paint: Callable[[str], None],
    refuse: Callable[[str, tuple[str, ...]], None],
    surface: Callable[[str], McpSurface] | None,
) -> None:
    """Answer ``mcp.set_enabled`` for a row the panel is showing, whoever defined that server.

    Two kinds of row, and the difference is which file the switch is allowed to write.

    **A definition this build owns** flips the ``enabled`` flag on the entry in
    ``mcp_servers.json`` — the file the panel already writes — and the process follows at once in
    whichever direction is safe: off closes the session now, on starts it now.

    **A definition found in someone else's configuration** cannot be edited, and that is not a
    technical limit. ``mcp/discovery.py`` has refused to write ``~/.claude.json`` or ``.mcp.json``
    since ADR-022, because a tool that edits the configuration which grants reach is a privilege
    escalation with a friendly name — and the escalation does not become friendly because the
    change was in the safe direction. So the switch is a *name* in Maximus's own file, and
    ``mcp/discovery.py`` applies it before it resolves anything else for that name.

    Off stops the process now either way. On starts it now only when this process still holds the
    command line it last started that server from; otherwise the row says the honest thing —
    ``applied: "restart"`` — instead of pretending a server it cannot name has come back.
    """
    owned = store.get(command.name)
    if owned is not None:
        try:
            updated = store.set_enabled(command.name, command.enabled)
        except McpStoreError as exc:
            refuse(exc.message, exc.fields)
            return
        if mcp is None:
            paint("restart")
            return
        if updated.enabled:
            await _start_process(mcp, updated.name, updated.spec())
        else:
            await _stop_process(mcp, updated.name)
        paint("live")
        return

    # Not ours. Before writing a veto for a name nobody declared, check the name against the list
    # the panel is actually showing: a typo here would otherwise sit in the file forever, silently
    # matching nothing.
    shown = surface("") if surface is not None else None
    if shown is None:
        refuse(
            "this build cannot see the servers it resolved, so it cannot switch one of them off",
            ("name",),
        )
        return
    if command.name not in {entry.name for entry in shown.servers}:
        refuse(
            f"no server named {command.name!r} is running or declared on this machine — the "
            "panel can only switch a server it is showing",
            ("name",),
        )
        return
    try:
        store.set_disabled(command.name, not command.enabled)
    except McpStoreError as exc:
        refuse(exc.message, exc.fields)
        return
    if mcp is None:
        paint("restart")
        return
    if not command.enabled:
        await _stop_process(mcp, command.name)
        paint("live")
        return
    spec = mcp.spec_for(command.name)
    if spec is None:
        paint("restart")
        return
    await _start_process(mcp, command.name, spec)
    paint("live")


def _limit_server(
    command: McpSetLimitsCommand,
    store: McpServerStore,
    mcp: ServerController | None,
    paint: Callable[[str], None],
    refuse: Callable[[str, tuple[str, ...]], None],
) -> None:
    """Answer ``mcp.set_limits``: how often one row's server may be called (ADR-091).

    Owned rows only, and that is the same standing rule as every other write here: a server found
    in another tool's configuration has no definition in this app's file, so there is nowhere
    honest to put a number for it. The browser row is the one row this build assembled itself and
    does not own in that sense, and it answers with the same refusal rather than with a number it
    cannot store.

    Synchronous, and deliberately not queued behind the tool-server owner task the way a change to
    a *connection* is: a limit is a number and a queue of waiting callers, not a subprocess, so
    there is no ordering hazard with a start or a stop to keep away from it. It is in force for the
    next call either way — including for a row that is switched off, whose numbers are waiting for
    the day it is switched on.
    """
    if store.get(command.name) is None:
        refuse(
            f"{command.name!r} has no definition in this app's own file, so this build has no "
            "place to write a limit for it — a server this build only found is limited in the file "
            "that declares it",
            ("name",),
        )
        return
    limits = ServerLimits(command.max_concurrent, command.min_gap_ms)
    try:
        store.set_limits(command.name, limits)
    except McpStoreError as exc:
        refuse(exc.message, exc.fields)
        return
    if mcp is not None:
        mcp.set_limits(command.name, limits)
    # ``live`` is the honest word: the numbers bind the next call without a relaunch. Nothing about
    # the process changed, and the panel's notice says what was set rather than that a server came
    # up, because it did not.
    paint("live")


async def _dismiss_server(
    command: McpSetDismissedCommand,
    store: McpServerStore,
    mcp: ServerController | None,
    paint: Callable[[str], None],
    refuse: Callable[[str, tuple[str, ...]], None],
    surface: Callable[[str], McpSurface] | None,
) -> None:
    """Answer ``mcp.set_dismissed``: take a row this build assembled out of the panel (ADR-081).

    One row in the panel has no definition to delete. The browser server's command line is
    assembled at startup from a runtime and a browser found on disk (ADR-035), so ``mcp.remove``
    refuses it — there is no entry in this app's own file to delete, and answering a remove with a
    report of a deletion that never happened would be a lie about a file. The decision that *is*
    available is the one behind the row: that this build should stop assembling that command line
    and stop listing it. Writing the name to ``dismissed`` does both, because the same list feeds
    the startup veto and the panel's own filter, and a row that is hidden while its process keeps
    running would be a hiding worth nothing.

    Bringing it back is the same write in the other direction, and it is offered on purpose: a
    removal that cannot be undone from the place it was made is a control that has to be answered
    by editing a file. This process still holds the command line it last started a server from, so
    a bring-back in the same session can start it live; across a restart the name comes back as
    ``applied: "restart"``, which is the honest word for a decision this build cannot yet apply.

    Two kinds of row are refused, and both refusals point at the control that fits. A definition
    this app owns has ``mcp.remove``, which deletes the definition and leaves nothing to bring
    back. A server found in someone else's configuration is declared in a file this build reads and
    never writes, and hiding that declaration from the panel would put "why is there no browser"
    back where it was before ADR-036 — the switch on such a row is the control, and the row stays.
    """
    if not command.dismissed:
        if not store.is_dismissed(command.name):
            refuse(
                f"{command.name!r} is not dismissed, so there is nothing here to bring back",
                ("name",),
            )
            return
        try:
            store.dismiss(command.name, False)
        except McpStoreError as exc:
            refuse(exc.message, exc.fields)
            return
        if mcp is None:
            paint("restart")
            return
        spec = mcp.spec_for(command.name)
        if spec is None:
            # The name is allowed again and the row comes back either way; only the start waits,
            # because this process never started that server and so never held a line for it.
            paint("restart")
            return
        await _start_process(mcp, command.name, spec)
        paint("live")
        return

    shown = surface("") if surface is not None else None
    if shown is None:
        refuse(
            "this build cannot see the servers it resolved, so it cannot remove one of them",
            ("name",),
        )
        return
    row = next((entry for entry in shown.servers if entry.name == command.name), None)
    if row is None:
        refuse(
            f"no server named {command.name!r} is listed by this build — the panel can remove "
            "only a row it is showing",
            ("name",),
        )
        return
    if row.editable:
        refuse(
            f"{command.name} is defined in this app's own file, and a definition written there "
            "is removed by deleting it — that row's own remove does that, and it leaves nothing "
            "behind to bring back",
            ("name",),
        )
        return
    if row.source != "browser":
        refuse(
            f"{command.name} is declared in {row.source}, a file this build reads and never "
            "writes — the row stays so that the declaration is still visible, and the switch on "
            "it is what says this build will not start it",
            ("name",),
        )
        return
    try:
        store.dismiss(command.name, True)
    except McpStoreError as exc:
        refuse(exc.message, exc.fields)
        return
    if mcp is not None:
        await _stop_process(mcp, command.name, reason="removed from the server panel")
    paint("live")


async def _switch_tool(
    command: McpSetToolEnabledCommand,
    store: McpServerStore,
    mcp: ServerController | None,
    paint: Callable[[str], None],
    refuse: Callable[[str, tuple[str, ...]], None],
    surface: Callable[[str], McpSurface] | None,
) -> None:
    """Answer ``mcp.set_tool_enabled``: one advertised tool, one switch (ADR-068).

    Decide, write, apply, repaint — the order every other command here uses. The check that comes
    first is what stops a typo being filed away silently: the rows the panel is showing are the
    only evidence this process has that a tool exists, so a name that is not among them is refused
    to the person's face rather than written into a veto list where it would match nothing and
    read, for years, like a decision.

    Off takes the tool out of the model's offer now. On puts it back from the pool this build
    classified when the server advertised it, which is why it cannot introduce a server, a command
    line or a name nobody classified — the reach ADR-051 keeps fixed at startup stays fixed. A tool
    that a gate refused keeps that gate's reason whatever this switch says, and the row shows both.

    A veto that cannot be applied live is still kept. If the server closed between the paint and
    this call, the decision belongs to the name and not to the session: the next time that server
    advertises, the tool is not offered.
    """
    shown = surface("") if surface is not None else None
    if shown is None:
        refuse(
            "this build cannot see the tools its servers advertise, so it cannot switch one",
            ("tool",),
        )
        return
    row = next(
        (
            item
            for item in shown.tools
            if item.server == command.server and item.tool == command.tool
        ),
        None,
    )
    if row is None:
        refuse(
            f"{command.server} has advertised no tool named {command.tool!r} to this process — a "
            "tool can be switched only while its server is connected and has answered, and only "
            "under the name the server itself advertises",
            ("tool",),
        )
        return
    try:
        store.set_tool_disabled(command.server, command.tool, not command.enabled)
    except McpStoreError as exc:
        refuse(exc.message, exc.fields)
        return
    if mcp is None:
        # Written, not applied: this process has no tool servers, and saying which of the two
        # happened is the difference between a saved decision and a claimed one.
        paint("restart")
        return
    problem = await mcp.set_tool_enabled(command.server, command.tool, command.enabled)
    if problem:
        log.warning("mcp: %s", problem)
    paint("live")


def _set_head(
    command: McpSetHeadCommand,
    store: McpServerStore,
    mcp: ServerController | None,
    paint: Callable[[str], None],
    refuse: Callable[[str, tuple[str, ...]], None],
    surface: Callable[[str], McpSurface] | None,
) -> None:
    """Answer ``mcp.set_head``: may this server act while the person is watching (ADR-092, ADR-110)?

    Decide, write, apply, repaint — the order every other command here uses. One check comes first,
    the standing rule about a name this process cannot see: a row the panel is not showing is
    refused rather than filed away in a list where it would match nothing and read, for years, like
    a decision. What ADR-110 removed is the second refusal this handler used to carry, the one that
    answered for a watched surface on the grounds that the question did not apply to it. The person
    asked for the switch on every row, and the answer to the question is still this process's to
    make — what changed is that a watched surface starts allowed instead of starting unreachable, so
    leaving the row alone keeps exactly the behaviour ADR-092 measured.

    Which of the two file keys the decision lands in follows the row, and the row's exemption is
    *asked*, never inferred from the name: the panel's row is read first because that is the row the
    click came from, and where there is no panel to read the registry is asked, because it is the
    only object that has seen an advertisement. The two lists have opposite defaults, so getting
    this wrong does not crash anything — it writes a decision that matches nothing while the switch
    on screen keeps saying what it was clicked to say.

    Live, and not queued behind the owner task, for the reason ``mcp.set_limits`` gives: no
    session is touched, so there is no ordering with a start or a stop to protect. The server
    stays connected and keeps advertising; what moves is whether its tools are in the model's
    offer, and its next advertisement re-derives the same answer from the same state.
    """
    shown = surface("") if surface is not None else None
    exempt: bool | None = None
    if shown is not None:
        row = next((item for item in shown.servers if item.name == command.name), None)
        if row is None:
            refuse(
                f"{command.name} is not a server this build is listing, so there is no row here to "
                "allow in head mode — the panel's own rows are the only names this can answer for",
                ("name",),
            )
            return
        exempt = row.head_exempt
    if exempt is None:
        exempt = mcp.is_head_exempt(command.name) if mcp is not None else False
    try:
        if exempt:
            # Opposite polarity, on purpose: for a surface you are watching, silence means allowed,
            # so switching it off is what has to be written down (ADR-110).
            store.set_head_refused(command.name, not command.allowed)
        else:
            store.set_head_allowed(command.name, command.allowed)
    except McpStoreError as exc:
        refuse(exc.message, exc.fields)
        return
    if mcp is None:
        # Written, not applied: this process has no tool servers, and saying which of the two
        # happened is the difference between a saved decision and a claimed one.
        paint("restart")
        return
    mcp.set_head_allowed(command.name, command.allowed)
    paint("live")


def _publish_settings_update(
    report: ChangeReport, bus: EventBus, settings: SettingsService | None = None
) -> None:
    """Put one ``SettingsService`` report on the bus, with the secrets masked off at the edge.

    Extracted from ``_apply_settings`` because a second caller arrived (ADR-108): ``mcp.grant_tool``
    stages two permission entries through the same service, and the panel that offered the button
    has to repaint from the same frame the settings panel reads — otherwise a window shows a tool
    as refused while the file beside it says it is allowed, which is the disagreement this build's
    whole surface design exists to prevent.

    Masked on the way out, not on the way in: the service's own report carries the real values for
    the consumers in this process, and this is the one boundary where they stop being anyone's
    business. A key typed into the panel must not travel back into the page that typed it.

    ``settings`` is what re-describes the touched paths for ``rows``. It is optional rather than
    required because a build can reach this function with no service of its own, and a frame that
    describes nothing is a frame the page folds the old way — which is what it did until the
    placeholder rows showed it that a patch had not landed.
    """

    changed, secrets = mask_secrets(report.changed)
    # The staged half is masked by the same call, not by a rule that remembers which half of a
    # report could hold a credential. No credential is restart-required in this build, so
    # ``staged_secrets`` is empty today; the call is what keeps it that way by construction.
    staged, staged_secrets = mask_secrets(report.staged)
    # The whole pending set travels alongside the patch's own half, for the reason it travels in
    # the report: a withdrawal stages nothing and changes nothing, so a delta would say "nothing
    # happened" to a window that still has a staged row to clear. Masked by the same call.
    pending, pending_secrets = mask_secrets(report.pending)
    # A value is not the whole of a row. For a path whose stored value is a placeholder, what the
    # process really uses and the patch that would put the built-in back both move *with* the value,
    # and a map of values carries neither — so the page folded a patch into a description that had
    # already gone stale beside it. Re-describe the paths this patch touched, masked by `describe()`
    # itself rather than by a second rule that has to remember which fields are credentials.
    touched = {*changed, *staged}
    rows = (
        ()
        if settings is None or not touched
        else tuple(item for item in settings.describe() if item.path in touched)
    )
    bus.publish(
        "settings.updated",
        SettingsUpdated(
            changed=changed,
            persisted=report.persisted,
            secrets=secrets,
            staged=staged,
            staged_secrets=staged_secrets,
            pending=pending,
            pending_secrets=pending_secrets,
            rows=rows,
        ),
    )


def _grant_tool(
    command: McpGrantToolCommand,
    bus: EventBus,
    settings: SettingsService | None,
    paint: Callable[[str], None],
    refuse: Callable[[str, tuple[str, ...]], None],
    surface: Callable[[str], McpSurface] | None,
) -> None:
    """Answer ``mcp.grant_tool``: stage the two entries one code-execution tool needs (ADR-108).

    The person was told, in the tools panel, that a tool "needs [mcp].register_tools and an
    explicit allow rule" — two keys in a file — while the button beside that sentence wrote to no
    file at all. This is the click that writes them, and the two checks that come first are the
    standing rule about a name this process cannot see and the standing rule about a control that
    would do nothing.

    **Staged, never live.** Both keys are restart-required, so ``SettingsService.update`` validates
    them, writes them to this app's own ``settings.json``, and keeps them out of this process's
    configuration. The tool stays refused in this session and the row says so; the next launch folds
    them in before the registry is built. That is not a limitation this handler works around — it is
    the reason a page's own script cannot widen the permission table of the process serving it.

    **Why the deny list is read before anything is written.** ``Policy.decide`` tries ``deny`` first
    and the stricter rule wins, so a name already in ``[permissions].deny`` makes an ``allow`` entry
    inert. Staging one anyway would be a button that changes two lists and offers nothing, and the
    refusal names the rule that outranks it. ``confirm`` is not refused: a tool named there is
    offered and still asked about, which is a real outcome and is logged as one.

    Synchronous, like ``mcp.set_head``: no tool-server session is touched, so there is no ordering
    with a start or a stop to protect, and the work is one validation pass and one small file write.
    """

    if settings is None:
        refuse(
            "this build has no settings service, so a permission cannot be staged from the panel",
            ("tool",),
        )
        return
    shown = surface("") if surface is not None else None
    if shown is None:
        refuse(
            "this build cannot see the tools its servers advertise, so it cannot grant one",
            ("tool",),
        )
        return
    row = next(
        (
            item
            for item in shown.tools
            if item.server == command.server and item.tool == command.tool
        ),
        None,
    )
    if row is None:
        refuse(
            f"{command.server} has advertised no tool named {command.tool!r} to this process — a "
            "permission can be staged only for a tool whose server is connected and has answered, "
            "and only under the name the server itself advertises",
            ("tool",),
        )
        return
    if command.granted and row.reason != "code-execution":
        # The other refusals the panel can print are decided by other things, and a grant would
        # change two lists without moving any of them: an unclassified tool is stopped by
        # ``[mcp].classify``, an invalid schema by the server's own advertisement, a name collision
        # by another server's tool, and an off row by the switch two centimetres away.
        refuse(
            f"{command.server}:{command.tool} is not held back for executing code — its row says "
            f"{row.reason!r} — so this would write two lists and offer nothing. The controls that "
            "apply are the switch on the row, and the tier picker that writes [mcp].classify for "
            "a tool nobody classified",
            ("tool",),
        )
        return

    config = settings.config
    pending = settings.pending_restart()
    # The list a grant joins is the one the *next launch* would read: the staged value when one is
    # waiting, the running value otherwise. Reading only the running config is how a second grant
    # would silently undo the first — a settings patch replaces a whole list, and the first grant is
    # sitting in the staged copy, not in the config this process is running with.
    register_now = tuple(pending.get(REGISTER_PATH, config.mcp.register_tools))
    allow_now = tuple(pending.get(ALLOW_PATH, config.permissions.allow))
    deny_now = tuple(pending.get(DENY_PATH, config.permissions.deny))
    confirm_now = tuple(pending.get(CONFIRM_PATH, config.permissions.confirm))
    register_name = register_entry(command.server, command.tool)
    allow_name = allow_entry(command.server, command.tool)

    if command.granted and (rule := matching_rule(deny_now, command.server, command.tool)):
        refuse(
            f"[permissions].deny already names {rule!r}, and the stricter rule always wins: an "
            f"allow entry for {command.server}:{command.tool} would be overruled by it. Take that "
            "rule out of [permissions].deny first — this build does not edit that list from here",
            ("tool",),
        )
        return

    register_next = merge(register_now, register_name, command.granted)
    allow_next = merge(allow_now, allow_name, command.granted)
    if register_next == register_now and allow_next == allow_now:
        refuse(
            (
                f"{command.server}:{command.tool} is already named in both lists this build reads "
                "at startup"
                if command.granted
                else f"{command.server}:{command.tool} is named in neither list, so there is "
                "nothing to take back"
            ),
            ("tool",),
        )
        return

    try:
        report = settings.update(
            {REGISTER_PATH: list(register_next), ALLOW_PATH: list(allow_next)}
        )
    except SettingsError as exc:
        refuse(exc.message, exc.fields)
        return

    _publish_settings_update(report, bus, settings)
    if command.granted:
        # Stated in the log because it is the sentence the button's bubble has to get right: an
        # ``allow`` entry for a tool nothing else names means the model runs it with no card in
        # front of it. A worker tool is the exception the delegation gate holds regardless.
        log.info(
            "mcp: %s:%s allowed for the next launch — %s",
            command.server,
            command.tool,
            "a call will still raise a card, because [permissions].confirm names it"
            if matching_rule(confirm_now, command.server, command.tool)
            else "a call will run with no card in front of it",
        )
    else:
        log.info("mcp: %s:%s grant withdrawn for the next launch", command.server, command.tool)
    # ``grant`` and not ``restart``. The panel's sentence for ``restart`` is about a definition the
    # *tool servers* pick up when they next start, and that sentence is false here: these two lists
    # are read once, when this process builds its registry, so restarting a server would leave the
    # tool refused. The fourth value is what lets the panel say which restart the click waits on.
    paint("grant")


#: What each tier means for the next call, in the sentence the log and the panel carry (ADR-157).
#: ``permissions/policy.py`` decides the call from the tier; these are its words, not new rules.
_TIER_CONSEQUENCE = {
    "read-only": "a call will run with no card in front of it",
    "reversible-write": "a call will run with no card in front of it",
    "destructive": "a call will ask you first, every time",
    "code-execution": "the tool is still not offered until this app's allow pair names it",
    "unclassified": "a call will still be denied — the tier records that the effect stays unknown",
}


def _set_classify(
    command: McpSetClassifyCommand,
    bus: EventBus,
    settings: SettingsService | None,
    paint: Callable[[str], None],
    refuse: Callable[[str, tuple[str, ...]], None],
    surface: Callable[[str], McpSurface] | None,
) -> None:
    """Answer ``mcp.set_classify``: stage one tool's effect tier into ``[mcp].classify`` (ADR-157).

    The refusal sentences the classifier has printed since ADR-069 all ended in the same
    instruction — *add it to [mcp].classify* — and until now the only writer of that table was a
    text file. This is the click that writes it: one ``<server>:<tool>`` key, one tier, staged
    through ``SettingsService.update`` like the grant pair and with the same standing rule — a
    running process never widens the table that decides what it may do, so this session keeps
    refusing the tool and the row says so.

    **Merged, never replaced.** A settings patch replaces a whole value, so the line joins the
    staged-or-current dict, exactly the read ``_grant_tool`` makes for its lists: the second
    classification of the day must not silently undo the first, or unset one tool and clobber the
    rest. **Qualified key, always.** The bare tool name would classify every server that ever
    advertises that word, which is the redundancy the picker exists to end.

    **Unset falls back, never past.** Taking the line back out returns the tool to the shipped
    table's verdict — or to refused when nothing else names it. The fail-closed floor this design
    is built on does not move in either direction: the picker can disagree with a shipped
    classification because the person's written verdict outranks the built-in table
    (``mcp/registry.py``), and it can never make an unnamed tool offerable.
    """

    if settings is None:
        refuse(
            "this build has no settings service, so an effect tier cannot be staged from the panel",
            ("tool",),
        )
        return
    shown = surface("") if surface is not None else None
    if shown is None:
        refuse(
            "this build cannot see the tools its servers advertise, so it cannot classify one",
            ("tool",),
        )
        return
    row = next(
        (
            item
            for item in shown.tools
            if item.server == command.server and item.tool == command.tool
        ),
        None,
    )
    if row is None:
        refuse(
            f"{command.server} has advertised no tool named {command.tool!r} to this process — a "
            "classification can be staged only for a tool whose server is connected and has "
            "answered, and only under the name the server itself advertises",
            ("tool",),
        )
        return

    pending = settings.pending_restart()
    # The dict the next launch reads: the staged copy when a patch is waiting, the running value
    # otherwise. (The tier itself was validated at the frame boundary — ``effect`` is a Literal,
    # and a word outside the five never reaches this handler.)
    classify_now = dict(pending.get(CLASSIFY_PATH, settings.config.mcp.classify))
    key = f"{command.server}:{command.tool}"
    if command.effect is None:
        if key not in classify_now:
            refuse(
                f"{command.server}:{command.tool} is not named in this app's own [mcp].classify, "
                "so there is no line to take back — what refuses it is the shipped table or the "
                "missing verdict itself, and this control does not edit those",
                ("tool",),
            )
            return
        classify_next = {name: tier for name, tier in classify_now.items() if name != key}
    elif classify_now.get(key) == command.effect:
        refuse(
            f"[mcp].classify already maps {key!r} to {command.effect!r} for the next launch — "
            "this would write the same line it is already waiting with",
            ("tool",),
        )
        return
    else:
        classify_next = {**classify_now, key: command.effect}

    try:
        report = settings.update({CLASSIFY_PATH: classify_next})
    except SettingsError as exc:
        refuse(exc.message, exc.fields)
        return

    _publish_settings_update(report, bus, settings)
    if command.effect is None:
        log.info(
            "mcp: %s:%s classification withdrawn for the next launch — it falls back to the "
            "shipped table, or to refused if nothing else names it",
            command.server,
            command.tool,
        )
    else:
        # Stated with its consequence because that is what the person is signing: the tier is not
        # a colour on a chip, it is the decision the next call will be read against.
        log.info(
            "mcp: %s:%s classified %s for the next launch — %s",
            command.server,
            command.tool,
            command.effect,
            _TIER_CONSEQUENCE[command.effect],
        )
    # The same fourth value as a grant: saved in the settings file, waiting for this process to
    # restart, and this session goes on refusing what the wall refused.
    paint("grant")


def _apply_settings(
    patch: dict[str, Any],
    settings: SettingsService | None,
    bus: EventBus,
    *,
    browser: BrowserSession | None = None,
    mcp: ServerController | None = None,
    mcp_store: McpServerStore | None = None,
    mcp_surface: Callable[[str], McpSurface] | None = None,
) -> None:
    """Apply a settings patch and report the outcome to every client.

    The answer goes out on the bus rather than back down the socket that asked: two windows
    can be open on one backend, and a setting changed in one has to be visible in the other.
    A refused patch is an event too — dropping it silently is the failure mode the whole
    protocol exists to avoid.

    Synchronous on purpose: the work is a validation pass and one small local file write, so
    a thread would be ceremony. It must stay that way if the overlay ever grows a network
    dependency.
    """
    if settings is None:
        bus.publish(
            "settings.rejected", SettingsRejected(reason="this build has no settings service")
        )
        return
    try:
        report = settings.update(patch)
    except SettingsError as exc:
        log.warning("settings patch refused: %s", exc.message)
        bus.publish("settings.rejected", SettingsRejected(reason=exc.message, fields=exc.fields))
    except Exception:  # pragma: no cover - a bug in the service must not drop the socket
        log.exception("settings update failed unexpectedly")
        bus.publish(
            "settings.rejected", SettingsRejected(reason="the settings service failed unexpectedly")
        )
    else:
        _publish_settings_update(report, bus, settings)
        # The chip is one control over three things as of ADR-092: the shell console, the browser
        # window, and whether each server may act at all while the person watches. Since ADR-110
        # the third half speaks for every row, the watched surfaces included, so both of the gate's
        # lists travel here. It is synchronous — the registry is a table of rows, no session is
        # touched, and the answer is in force for the model's next turn — so it runs here, ahead of
        # the relaunch below, so that the relaunch's own re-classification sees the mode the chip
        # just moved to.
        if "session.headed" in report.changed and mcp is not None:
            mcp.set_head_mode(
                headed=bool(report.changed["session.headed"]),
                allowed=mcp_store.head_allowed_names if mcp_store is not None else (),
                refused=mcp_store.head_refused_names if mcp_store is not None else (),
            )
            if mcp_surface is not None:
                # Repaint the panel in the same breath the chip moved: the rows that just lost
                # their tools to the gate should say so now, not at the next reconnect. A
                # snapshot, so it is not buffered: the next reconnect asks the hello instead.
                bus.publish("mcp.servers", mcp_surface("live"), replay=False)
        # The head switch is one control over two capabilities (ADR-035). A shell console is
        # decided per command, so that half is already live; a browser window is decided when the
        # MCP server launches it, so this half needs a relaunch — on its own task, because a
        # tool-server session belongs to the task that opened it and this function is a
        # synchronous settings consumer that must not block on a subprocess.
        if "session.headed" in report.changed and browser is not None and mcp is not None:
            # The store comes along because a removal is a decision, not a stopped process: the
            # panel can have taken this row out of the list in an earlier session, and the hub would
            # still happily relaunch the command line it last started (ADR-081).
            _spawn(
                _rehead_browser(
                    browser,
                    mcp,
                    dismissed=mcp_store is not None and mcp_store.is_dismissed(BROWSER_SERVER),
                ),
                bus=bus,
                # Named here rather than read off a command: this is the one path out of a
                # ``settings.update`` that leaves the handler, and the frame says which command
                # the person pressed.
                command_type="settings.update",
            )


def _request_restart(settings: SettingsService | None, bus: EventBus) -> None:
    """Tell every window a restart is coming, then ask this process to exit for it.

    The order is the whole care here, and it is not interchangeable. The frame is queued before the
    shutdown is requested so that the socket carrying the request can send it: this function runs
    inside that socket's own task, so it returns to its read loop and drains the queue before
    uvicorn's shutdown task gets a turn. Announcing the restart afterwards would race the shutdown
    against the one message whose whole job is to explain it — and a window that loses that race
    shows "connection lost" for a thing the person asked for.

    Nothing here stops the process. The handler the entry point installed does that, because the
    server owns the socket, the tasks and the graceful-timeout clock; a settings handler that could
    end the process directly would be a way to end the app with no shell in the loop to bring it
    back. And a request with nothing staged is refused, which is the only thing between a stray
    click and a restart loop.
    """
    if settings is None:
        bus.publish(
            "settings.rejected", SettingsRejected(reason="this build has no settings service")
        )
        return
    pending = settings.pending_restart()
    if not pending:
        message = "nothing is waiting for a restart — change a setting that needs one first"
        log.info("restart refused: %s", message)
        bus.publish("settings.rejected", SettingsRejected(reason=message))
        return
    bus.publish(
        "settings.restarting", SettingsRestarting(paths=tuple(sorted(pending))), replay=False
    )
    try:
        settings.request_restart()
    except SettingsError as exc:  # pragma: no cover - the check above is the same one
        log.warning("restart refused after announcing it: %s", exc.message)
        bus.publish("settings.rejected", SettingsRejected(reason=exc.message, fields=exc.fields))
