"""Process entry point.

``maximus serve`` binds an ephemeral loopback port, prints exactly one handshake line on
stdout, and runs until the shell tells it to stop:

    {"port": 54321, "token": "…", "version": "0.2.0", "protocol": 1, "bind_host": "127.0.0.1"}

The Tauri shell reads that line and injects it into the WebView; nothing else needs to
know the port, and two instances can never fight over a fixed one.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import secrets
import socket
import sqlite3
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import uvicorn
from pydantic import ValidationError

from . import __version__, helppages
from .agent.builtins import (
    LocalHandler,
    documents_search_tool,
    documents_status_tool,
    memory_tool,
    shell_tool,
)
from .agent.runtime import DEFAULT_HISTORY_LIMIT, AttachedFile, TurnRuntime
from .agent.tools import ToolRunner
from .answer_pictures import AnswerPictures, answer_pictures_hook, workspace_root
from .browser import BrowserProbe, BrowserSession, probe_browser
from .browser.discovery import BROWSER_SERVER
from .browser.scratch import BrowserScratch
from .browser.stop import BrowserStop
from .clock import AppClock
from .config import (
    DATABASE_NAME,
    AppConfig,
    ConfigError,
    adopt_legacy_data_dir,
    load_config,
)
from .delegation import DelegationService
from .delegation.service import engine_endpoint_for
from .diagnostics.logging_setup import attach_job_log, setup_logging
from .dream import DreamPipeline, DreamScheduler
from .events import PROTOCOL_VERSION, McpServerDefinition, McpSurface, McpToolRow
from .jobs import JobScheduler, QueueEngine
from .llm import EngineConfigError, ProviderHandle, build_provider
from .mcp.bundles import shipped_row, stage_shipped_bundles
from .mcp.catalog import RegistryCatalog
from .mcp.client import MAX_RESULT_IMAGE_WIRE_BYTES, McpHub
from .mcp.discovery import DiscoveryReport, discover, package_spec_of
from .mcp.lifecycle import McpOwner
from .mcp.limits import ServerLimits
from .mcp.own import McpServerStore, McpStoreError, OwnServer
from .mcp.registry import ToolRegistry, ToolSpec, tool_fields
from .mcp.stack import ToolStack
from .permissions.approvals import ApprovalLedger, JournalSink
from .permissions.policy import Policy
from .permissions.sounds import ApprovalSound
from .process_guard import watch_parent
from .rag.embedder import package_present as rag_package_present
from .rag.qdrant import availability as rag_availability
from .server.app import create_app
from .server.bus import EventBus
from .settings import (
    SettingsService,
    fold_overlay,
    generation_params,
    overlay_patch,
    recall_for,
)
from .shell import ShellService
from .skills import SkillFetcher, SkillsService, SkillStore
from .store import (
    AttachmentStore,
    ConversationStore,
    DocumentsStore,
    DreamStore,
    JobStore,
    MemoryStore,
    QueueStore,
    SecurityStore,
    connect,
    migrate,
)
from .store.attachments import model_image_for
from .store.db import SchemaTooNew
from .voice import (
    VoiceAvailability,
    VoicePipeline,
    WhisperOptions,
    piper_self_test,
    probe,
    whisper_self_test,
)

if TYPE_CHECKING:
    # Type-only (ADR-162): the composition root imports ``rag.service`` at runtime, at the one
    # place in ``serve`` that decides whether this process has a documents layer at all. The
    # night clock beside it (ADR-165) is type-only for the same reason — it is constructed at
    # one decided site, and only ever when the service above was.
    from .rag.scheduler import DocumentsScheduler
    from .rag.service import DocumentsService

log = logging.getLogger("maximus.main")

#: Exit code meaning "the person asked for this restart — launch me again" (ADR-051).
#:
#: The shell already supervises this process, and it counts an exit as a crash when the process did
#: not live long enough to be considered stable: it backs off, restarts, and gives up after five.
#: A restart the panel asked for would otherwise be indistinguishable from that — same exit, same
#: short uptime — so the difference has to be in the one thing the shell reads before it decides:
#: the code. It is a number rather than a line on stdout because the shell has to be able to tell
#: before it has read anything, and it is 3 because the small codes are spoken for: 0 is "it
#: stopped", 1 is what the probe commands return when the capability they probed is missing, and 2
#: is both a refused engine configuration and argparse's usage error.
#:
#: ``app/src-tauri/src/main.rs`` carries the same number, with the reasoning from the other side.
#: There is no shared header between a Rust binary and a Python package, so the two constants are
#: joined by this comment and by the restart probe, which fails if either side drifts.
RESTART_EXIT_CODE = 3


def _answer_picture_hook(config: AppConfig) -> Callable[[str], AnswerPictures]:
    """The hook that turns an answer's picture references into pictures.

    Called from both places that need one — the conversation store, which answers a window that is
    restoring a conversation, and the runtime, which answers the window watching the turn — so two
    hook objects exist in a running process. That is fine and is not the point: the point is that
    they are built by this one function, so the same reference becomes the same picture, or the
    same refusal, whether it is read live or read back the next morning.
    """
    return answer_pictures_hook(workspace_root(config.shell.cwd, config.paths.data_dir))


def _open_store(
    config: AppConfig, clock: AppClock | None = None
) -> tuple[
    ConversationStore | None,
    MemoryStore | None,
    DreamStore | None,
    JobStore | None,
    QueueStore | None,
    sqlite3.Connection | None,
]:
    """Open and migrate the conversation log, the memory store, the dream journal, the job log
    and the conversation queue.

    One connection for all three, on purpose: they are one database about one user, and two
    connections would mean two migrations racing each other over a WAL file neither owns.
    The raw transcript and the derived memories stay separate tables — and separate objects —
    so that "what was said" and "what Maximus concluded" cannot be confused for each other.

    ``[memory].enabled = false`` still opens the store. Turning recall off is a decision about
    what reaches a prompt; the explorer, the corrections and the export keep working, so a
    user can switch memory off and still see and delete what was stored while it was on.
    ``[dream].enabled = false`` opens the journal for the same reason: a run that happened
    while dream was on stays readable, and its proposals stay decidable. The job store opens
    unconditionally too, and for a reason specific to it — a job definition is something the user
    wrote, and a schedule that vanished because a switch was flipped would be their work deleted by
    a setting they were only trying to pause it with.
    """
    path = config.paths.data_dir / DATABASE_NAME
    try:
        conn = connect(path)
        version = migrate(conn)
        # Attached files live in their own directory under the data dir and their own table, and the
        # conversation store carries the handle: a turn's rows should be written by the call that
        # writes the turn, and the HTTP endpoint needs the same object the runtime reads through.
        attachments = AttachmentStore(conn, config.attachments_dir)
        store = ConversationStore(
            conn,
            attachments=attachments,
            answer_pictures=_answer_picture_hook(config),
            # The browser's scratch directory, so ending or deleting a conversation takes the files
            # its browser tools saved with it. The paths are the store's (``tool_calls.files``);
            # this object is only the half that knows how to unlink inside one root.
            scratch=BrowserScratch(config.browser_output_dir),
        )
        memory = MemoryStore(conn)
        dreams = DreamStore(conn)
        job_store = JobStore(conn, clock=clock)
        # The conversation queue (ADR-202), on the same connection for the same one-database
        # reason as the four above it. Built either way like the job log: a row the person
        # pressed is their work, and a queue that vanished because a switch was flipped would
        # be their prompts deleted by a setting they were only trying to pause.
        queue_store = QueueStore(conn)
    except (sqlite3.Error, SchemaTooNew, OSError) as exc:
        log.error(
            "conversation store unavailable (%s): %s — running without persistence",
            type(exc).__name__,
            exc,
        )
        return None, None, None, None, None, None
    log.info("conversation store: %s (schema v%s)", path, version)
    if not config.memory.enabled:
        log.info("memory: recall disabled by configuration ([memory].enabled = false)")
    if not config.dream.enabled:
        log.info("dream: off ([dream].enabled = false) — the journal stays readable")
    counts = job_store.counts()
    if counts["enabled"]:
        log.info(
            "jobs: %d scheduled job(s), %d run(s) recorded, %d failed",
            counts["enabled"],
            counts["runs"],
            counts["failed"],
        )
    elif counts["jobs"]:
        log.info("jobs: %d job(s) defined, none enabled", counts["jobs"])
    return store, memory, dreams, job_store, queue_store, conn


def attachment_lookup_for(
    store: ConversationStore | None,
) -> Callable[[tuple[str, ...]], tuple[AttachedFile, ...]] | None:
    """The runtime's view of the attachment store: ids in, names and paths out.

    A hook in the same shape as the memory recall and the skills block — the runtime never learns
    that SQLite exists, which is what keeps a turn testable without a database.

    The conversation is read at call time and not captured. "New conversation" moves the append
    target, and an attachment id is only ever valid in the conversation that uploaded it, so the
    check has to be against whichever conversation is current when the message arrives.

    ``None`` when there is no store: the runtime then refuses a turn that arrives with ids instead
    of quietly answering as though no file had been attached (ADR-066).
    """
    if store is None or store.attachments is None:
        return None
    attachments = store.attachments

    def lookup(attachment_ids: tuple[str, ...]) -> tuple[AttachedFile, ...]:
        resolved = attachments.resolve(attachment_ids, store.active_conversation_id())
        items = []
        for item in resolved:
            # The one place an attached file's bytes are lifted for the model (ADR-152). The
            # bytes decide whether this is a picture the send can carry — never the name or the
            # page-reported type — and the runtime stays ignorant of the disk either way: it is
            # handed ``image_mime``/``image_data`` or empty strings and only ever *names* the
            # files it was not given pixels for. ``("", "")`` from a real-but-oversized picture
            # is a different answer from ``None``: the block can then say the picture was too
            # large to show instead of silently treating it as some other kind of file.
            picture = model_image_for(item)
            items.append(
                AttachedFile(
                    name=item.name,
                    path=item.path,
                    bytes=item.bytes,
                    media_type=item.media_type,
                    id=item.id,
                    image_mime=picture[0] if picture else "",
                    image_data=picture[1] if picture else "",
                )
            )
        return tuple(items)

    return lookup


def _server_veto(store: McpServerStore | None) -> frozenset[str]:
    """Every name this build must not start, whoever wrote the definition.

    Three lists, and all three are needed. An entry in Maximus's own file that is switched off, a
    name switched off by name because its definition lives in a file Maximus reads and never
    writes, and a name this build was told to stop assembling and stop listing. The first one has
    to be in here rather than handled by leaving the entry out of ``own_servers``, because leaving
    it out means a *different* definition of the same name wins — turning off your own
    ``playwright`` entry would hand the browser to ``~/.claude.json``. The third is in here for the
    mirror-image reason: a row the panel hides is only an honest hiding if the process behind it is
    really not running.
    """
    off = set(store.disabled_names) if store is not None else set()
    if store is not None:
        off |= store.dismissed_names
        off |= {server.name for server in store.entries() if not server.enabled}
    return frozenset(off)


def _wanted_servers(config: AppConfig, store: McpServerStore | None) -> tuple[str, ...]:
    """The names to resolve, which is ``[mcp].servers`` plus every entry defined here.

    An entry Maximus owns starts on its own ``enabled`` flag. It used to have to be named in
    ``[mcp].servers`` as well, and that was a defect with a misleading symptom: a server added
    through the panel started the moment it was added, and then did not start after a restart,
    because the thing that made it start the first time was the panel and the thing that decides
    after a restart was a config list nobody had touched. One switch per row is the fix — the
    row's own flag for a definition this file holds, ``[mcp].servers`` for a definition found in
    someone else's configuration, where naming it is the act of adopting it.
    """
    names = list(config.mcp.servers)
    if store is not None:
        names += [server.name for server in store.entries()]
    return tuple(dict.fromkeys(names))


def _repoint_worker(
    report: DiscoveryReport, delegation: DelegationService | None
) -> DiscoveryReport:
    """Swap a resolved worker row for the spec ``[delegation]`` resolved, and say why.

    The row is an ordinary tool-server definition, so discovery already resolved it — and if the
    hub started that one, the worker would run with no working directory of ours, no kernel
    guard, and no code-execution default. ADR-028's properties are all about the *spawn*, so the
    spawn is what gets replaced: same name, same pinned command line, plus the directory and the
    guard. Everything downstream — classification, the permission table, the card, the activity
    rows — is the machinery that already runs for every other server.
    """
    if delegation is None:
        return report
    plan = delegation.plan
    if plan.spec is None:
        return report
    kept = [spec for spec in report.servers if spec.name != plan.spec.name]
    return replace(
        report,
        servers=tuple([*kept, plan.spec]),
        skipped=tuple(s for s in report.skipped if s.name != plan.spec.name),
    )


def _discover_tools(
    config: AppConfig,
    store: McpServerStore | None = None,
    browser: BrowserProbe | None = None,
    delegation: DelegationService | None = None,
) -> DiscoveryReport:
    """What the tool configuration on this machine resolves to, with every refusal named.

    Three sources, and the order is what decides a name collision (ADR-036): the servers the
    person defined in Maximus's own file win over the ones found in someone else's configuration,
    and the browser this build assembled from what it measured wins over both — see
    :func:`_prefer_measured_browser`. Nothing here writes any of those files.
    """
    veto = _server_veto(store)
    report = discover(
        enabled=_wanted_servers(config, store),
        pins=config.mcp.pins,
        own_servers=store.definitions() if store is not None else (),
        disabled=veto,
    )
    report = _prefer_measured_browser(config, report, store, browser, veto)
    if delegation is not None:
        # Resolved here rather than at the point of spawn, so the refusals land in the same
        # startup pass as every other server's and reach the log, the panel and ``hello`` from
        # one place. A worker that could not be resolved is a problem line, never a silent
        # absence: "delegation is on and nothing happened" is the exact state a person cannot
        # act on without a sentence naming what was missing.
        delegation.prepare(store.entries() if store is not None else ())
        for problem in delegation.plan.problems:
            log.warning("delegation: %s", problem)
        report = _repoint_worker(report, delegation)
    return report


def _prefer_measured_browser(
    config: AppConfig,
    report: DiscoveryReport,
    store: McpServerStore | None,
    browser: BrowserProbe | None,
    veto: frozenset[str] = frozenset(),
) -> DiscoveryReport:
    """Put this build's own measured browser definition in the browser's slot.

    The name ``playwright`` can come from three places at once: the user's own
    ``~/.claude.json`` (where it floats on ``@latest``, which ADR-022 refuses), a definition in
    ``mcp_servers.json``, and the command line this build assembled from a runtime and a browser
    it actually found on disk. Only the last one is something the head/headless switch can
    relaunch, and a switch that controls nothing is a control that lies — so the measured one
    wins, and the fact that something else was passed over is said out loud rather than left for
    the person to infer from a browser they did not configure.

    Customising the browser is still possible; it is just done through ``[browser]``, which is
    what this definition is built from, rather than by replacing the one command line that the
    visibility switch is written against.
    """
    if browser is None or BROWSER_SERVER not in config.mcp.servers:
        return report
    spec = browser.server_spec()
    if spec is None:
        return report

    off = BROWSER_SERVER in veto
    replaced = [
        server
        for server in (*report.servers, *report.skipped)
        if server.name == BROWSER_SERVER
    ]
    servers = [server for server in report.servers if server.name != BROWSER_SERVER]
    skipped = [server for server in report.skipped if server.name != BROWSER_SERVER]
    # The refusal that produced one of those entries — usually a floating ``@latest`` — is
    # dropped with it: reporting a problem this build has already resolved reads as a failure.
    problems = [p for p in report.problems if not p.startswith(f"{BROWSER_SERVER}:")]
    if not off:
        for old in replaced:
            log.info(
                "mcp: the %s server from %s (%s) is not used — this build starts the one it "
                "measured on this machine, which is the one the head/headless switch relaunches. "
                "Set [browser].executable_path or [browser].channel to change which browser "
                "opens.",
                BROWSER_SERVER,
                old.source,
                " ".join((old.command, *old.args[:2])),
            )
        if store is not None and store.get(BROWSER_SERVER) is not None:
            problems.append(
                f"{BROWSER_SERVER}: the definition you wrote in {store.path.name} is not used — "
                "this build starts the browser it measured itself, because that is the one the "
                "head/headless switch controls. Use [browser].executable_path, [browser].channel "
                "or [browser].isolated to change it."
            )
    # Switched off, and the measured command line is still the one worth showing. The alternative
    # is the row changing identity under the person who just clicked: it read "assembled by this
    # build from what it measured on this machine" while it was running, and would read "from your
    # own Claude configuration" the moment it was not — a different command line, from a file this
    # build never runs, for a browser they turned off themselves.
    if off:
        return DiscoveryReport(
            servers=tuple(servers),
            problems=tuple(problems),
            read_from=report.read_from,
            skipped=(spec, *skipped),
        )
    return DiscoveryReport(
        servers=(spec, *servers),
        problems=tuple(problems),
        read_from=report.read_from,
        skipped=tuple(skipped),
    )


def _build_tools(
    config: AppConfig,
    report: DiscoveryReport,
    memory: MemoryStore | None,
    shell: ShellService | None = None,
    disabled_tools: Mapping[str, Sequence[str]] | None = None,
    limits: Mapping[str, ServerLimits] | None = None,
    headed: bool = False,
    head_allowed: Iterable[str] = (),
    head_exempt: Iterable[str] = (),
    head_refused: Iterable[str] = (),
    delegation: DelegationService | None = None,
    documents: DocumentsService | None = None,
    #: The grant journal this process writes to (ADR-194). The ledger hands it one row per
    #: grant act; ``None`` is the no-persistence path, and the ledger then stays exactly what
    #: it always was — a witness that cannot be written to costs no permission.
    grant_journal: JournalSink | None = None,
) -> tuple[ToolStack | None, tuple[str, ...]]:
    """The tool stack and any problem found wiring it, or ``(None, ())`` when there is none.

    ``None`` is a configuration, not a failure: the assistant answers turns, and a model
    that asks for a tool is told so by name (``runtime._run_turn``). What it must never be
    is silent — the reasons come from ``report`` and go to the log and to ``session.hello``.

    A built-in tool does not depend on an MCP server existing. Turning the browser off is a
    decision about the browser, and must not quietly take away the tools this process
    implements itself; equally, a built-in is no reason to start a server nobody enabled.

    ``shell`` is the shell service when the config asked for one (ADR-034). It is passed in
    rather than built here because it discovers the executable and the working directory, and
    both have to be settled before the model is offered a tool that runs something.

    ``disabled_tools`` is the person's per-tool veto as it stands on disk (ADR-068). It is passed
    in rather than read here because this function does not know where the data directory is, and
    a second reader of one file is a second answer about what it says.

    ``limits`` is the same idea for the two numbers on a row (ADR-091): how many calls one server
    may have in flight, and how far apart their starts must be. Only the rows that ask for
    something are in it, so the hub's rule is that a gate exists exactly for the names it was
    handed — which is also how a server found in someone else's configuration stays unthrottled by
    a file it never wrote.

    The four ``head_*`` arguments are the head gate (ADR-092, widened by ADR-110): whether the
    person is watching, which ordinary servers they have allowed to act while they are, which rows
    are the watched surfaces and so start allowed, and which of *those* they have switched off. All
    four default to "no gate", and the report commands leave them at that default on purpose:
    ``maximus mcp --connect`` answers what the servers *advertise*, which is a different claim from
    what the running app offers a model, and a report that quietly dropped the servers held back
    while you watch would blur the two.
    """
    policy = Policy(
        allow=config.permissions.allow,
        confirm=config.permissions.confirm,
        deny=config.permissions.deny,
    )
    builtins: list[tuple[ToolSpec, LocalHandler]] = []
    if memory is not None and config.memory.enabled and config.memory.remember_tool:
        builtins.append(memory_tool(memory))
    elif memory is not None and not config.memory.remember_tool:
        log.info("memory: the model is not offered memory_remember ([memory].remember_tool)")
    if shell is not None:
        if not shell.available:
            log.warning("shell: enabled, but no shell was found — shell_run is not offered")
        else:
            spec, handler = shell_tool(shell)
            # Asked of the real rule table rather than guessed from the config lists: the answer
            # is what the model will actually get, and the reason is the sentence the approval
            # card would show. A code-execution tool nobody named is refused by default, and a
            # user who enabled the capability and never hears about that default has a feature
            # that appears broken.
            decision, reason = policy.decide(spec)
            if decision == "deny":
                log.warning(
                    "shell: shell_run is offered but every command will be refused — %s. Name it "
                    "in [permissions].confirm to be asked before each one, or in .allow to stop "
                    "being asked (which also drops the confirmation this tool asks for itself)",
                    reason,
                )
            else:
                log.info(
                    "shell: shell_run offered, and the rule table says %s (%s)",
                    decision,
                    reason,
                )
            builtins.append((spec, handler))
    if documents is not None:
        # ADR-163: the model's two documents reads, behind the restart-required switch. Since
        # ADR-198 that switch ships ON — this machine's setting, asked for as the shipped one —
        # so a fresh install DOES offer the model the door into the person's documents; on a
        # machine running no database that door answers honestly that the database is not there,
        # and the panel's connection probe (ADR-196) says the same thing before the model is
        # asked anything. ADR-108's reason — a fresh install never offered that door, and a
        # running process cannot widen it mid-session — still says why the switch is
        # restart-required; what moved is which side of it ships. The panel stays armed either
        # way (ADR-162: its gate is store + the ``[rag]`` extra, never ``enabled``). The floor
        # is the spec file itself: ``register_local`` compiles ``effect="read-only"`` from
        # source, so ``[mcp].classify`` is never consulted.
        if config.rag.enabled:
            for pair in (documents_search_tool(documents), documents_status_tool(documents)):
                spec, handler = pair
                # Asked of the real rule table rather than assumed (the shell block's
                # precedent): read-only defaults to ``allow`` — no card, every call logged —
                # but the person's own ``[permissions]`` entries change what the honest
                # startup line is.
                decision, reason = policy.decide(spec)
                if decision == "deny":
                    log.warning(
                        "documents: %s is offered but every call will be refused — %s. Remove "
                        "it from [permissions].deny to let the model ask its own documents "
                        "question, or name it in .confirm to be asked before each one",
                        spec.remote_name,
                        reason,
                    )
                builtins.append(pair)
            log.info(
                "documents: the model is offered documents_search and documents_status "
                "([rag].enabled = true); read-only calls need no card unless the person "
                "named one"
            )
        else:
            log.info(
                "documents: the panel is armed, but the model is not offered the documents "
                "tools ([rag].enabled = false, restart-required)"
            )
    if not config.mcp.enabled:
        log.info("mcp: disabled by configuration ([mcp].enabled = false)")
    else:
        for problem in report.problems:
            log.warning("mcp discovery: %s", problem)
        # A server that is defined and switched off is not a failure, so this is not a warning —
        # but a startup log that says only "2 server(s) connected" leaves the reader to guess
        # whether the third definition was ignored or refused. Saying which ones were left alone,
        # and where to see them, is what makes a shipped default that starts off legible.
        if report.skipped:
            log.info(
                "mcp: %d server(s) defined and switched off, so not started: %s — the panel "
                "lists them with their command line, and `maximus mcp` prints the same list "
                "without starting anything",
                len(report.skipped),
                ", ".join(spec.name for spec in report.skipped),
            )
        if not report.servers:
            log.warning(
                "mcp: no enabled server resolved to something startable — the assistant will "
                "answer without tools (run `maximus mcp` to see why)"
            )
    if not builtins and not (config.mcp.enabled and report.servers):
        return None, ()
    # The worker's server name, empty when this process resolved no worker. Every use below is
    # keyed on that one name, so a build with no delegation layer behaves byte-for-byte as it did
    # before this milestone existed.
    worker = delegation.server if delegation is not None else ""
    registry = ToolRegistry(
        classify_overrides=config.mcp.classify,
        register=config.mcp.register_tools,
        disabled_tools=disabled_tools,
        headed=headed,
        head_allowed=head_allowed,
        head_exempt=head_exempt,
        head_refused=head_refused,
        worker_servers=(worker,) if worker else (),
    )
    problems: list[str] = []
    if builtins:
        problems.extend(registry.register_local(spec for spec, _ in builtins))
    hub = McpHub(
        report.servers if config.mcp.enabled else [],
        connect_timeout_s=config.mcp.connect_timeout_s,
        call_timeout_s=config.mcp.call_timeout_s,
        limits=limits,
        # ADR-028: a worker does not inherit the tool servers' wall clock. Its own number comes
        # from ``[delegation].timeout_s`` and reaches the hub as a per-server override, so
        # ``[mcp].call_timeout_s`` keeps meaning exactly what it meant for every other row.
        call_timeout_overrides=({worker: config.delegation.timeout_s} if worker else {}),
    )
    # The grants stay memory-only — that is this ledger's standing law — but every act on a
    # grant gets a witness row in the journal when this process has one (ADR-194).
    approvals = ApprovalLedger(journal=grant_journal)
    # One cue object for the process (ADR-153): the settings patch path reconfigures this same
    # instance, so there is no second copy of "which sound does a card make" to fall out of step.
    approval_sound = ApprovalSound(
        mode=config.permissions.approval_sound,
        path=config.permissions.approval_sound_file,
    )
    runner = ToolRunner(
        registry,
        hub,
        policy,
        approvals,
        approval_timeout_s=config.permissions.approval_timeout_s,
        max_result_chars=config.mcp.max_result_chars,
        max_rounds=config.mcp.max_rounds,
        repeat_limit=config.mcp.repeat_limit,
        desktop_wait_s=config.mcp.desktop_wait_s,
        local_tools={spec.name: handler for spec, handler in builtins},
        delegation=delegation,
        # The same directory the browser server was started in — one object, so the path the
        # runner reads back and the path the store later removes cannot disagree. Empty when this
        # build has no browser row, in which case the runner reads nothing back and records
        # nothing, which is what it did before this existed.
        browser_scratch=BrowserScratch(config.browser_output_dir),
        approval_sound=approval_sound,
    )
    return ToolStack(hub, registry, policy, approvals, runner), tuple(problems)


def _mcp_surface(
    store: McpServerStore,
    report: DiscoveryReport,
    stack: ToolStack | None,
    *,
    applied: str = "",
    worker_name: str = "",
    worker_problems: Sequence[str] = (),
    worker_cwd: str = "",
) -> McpSurface:
    """Every tool server this build knows about, and what came of each one.

    Two lists merged into one, because the panel has to answer "why is there no browser" and
    "why is the server I just added not running" from the same place: the definitions the person
    wrote (editable, and the only ones the UI may change), and the servers that were resolved
    into a command line — including the browser this build assembled itself, and anything found in
    another tool's configuration, which is listed read-only so its presence is not a mystery.

    A name defined but not running is shown as not running, with the reason on its own line. The
    alternative — leaving it out — is how "my tools disappeared" becomes a guess.

    A dismissal is the one exception to that rule, and the only one the person chose: a name they
    removed from the panel is left out of the list and named in ``dismissed`` instead, where the
    panel can say what is missing and offer the one control that puts it back.
    """
    statuses = {status.name: status for status in (stack.hub.statuses() if stack else ())}
    entries: list[McpServerDefinition] = []
    seen: set[str] = set()

    def head_grant(name: str, exempt: bool) -> bool:
        """Where this row's "Head" switch sits (ADR-092, as ADR-110 widened it).

        The file is still the authority, but since ADR-110 there are two lists with opposite
        defaults, so the row's kind decides which one is asked: an ordinary row reads on only when
        it was named, a watched surface reads on until it was named. A row nobody has ever touched
        therefore reads **off** in the first case and **on** in the second, and both of those are
        the behaviour ADR-092 measured — which is the whole reason the split exists rather than one
        list with a flag in it.
        """
        if exempt:
            return not store.is_head_refused(name)
        return store.is_head_allowed(name)

    def head_exempt(name: str) -> bool:
        """Whether this row is one of the watched surfaces (ADR-092, re-read by ADR-110).

        Not "whether the chip speaks for this row" — since ADR-110 the chip speaks for every row,
        which is what the person asked for. This answers which rows **start allowed**, and the panel
        needs the answer for that: it decides which of the two lists a click writes, and it is what
        makes an untouched browser row draw its switch **on** instead of off.

        Asked of the registry, which is the only object here that has seen an advertisement: a
        desktop server is exempt because it acts on the screen you are watching, not because of
        its name. For a build with no tool servers at all, the browser row is still the browser
        row.
        """
        if stack is None:
            return name == BROWSER_SERVER
        return stack.registry.is_head_exempt(name)

    for server in store.entries():
        status = statuses.get(server.name)
        problem = (status.problem or "") if status else (
            "" if server.enabled else "disabled — this build does not start it"
        )
        if not problem and worker_problems and server.name == worker_name:
            # The row is real, the definition resolved, and the *worker* still did not start —
            # because of a directory, a pin or an inference clash that no server status carries.
            # Without this the panel would show a row that looks merely idle, which is the one
            # state ADR-028's refusals must never be allowed to reach.
            problem = "; ".join(worker_problems)
        # A worker row says so, and says where it runs. The model is never handed a directory
        # argument, so this is the only place a person can read the answer to "where did that
        # program start" — and ADR-028's sixth property is that a delegation is visible, which
        # starts with the row being labelled as one rather than looking like any other server.
        note = server.note
        if worker_cwd and server.name == worker_name:
            note = " ".join(
                part
                for part in (
                    server.note,
                    f"delegated worker — started in {worker_cwd}, and its tools are "
                    "classified as code execution",
                )
                if part
            )
        # One read, two uses: the version the row is pinned to, and whether the update control has
        # anything to work on at all (ADR-088). A row whose command is a path has neither.
        fetched = package_spec_of(server.spec())
        # One read, two uses again: which of the two head lists the grant is read out of, and the
        # flag that tells the panel which one a click will write (ADR-110).
        exempt = head_exempt(server.name)
        entries.append(
            McpServerDefinition(
                name=server.name,
                command=server.command,
                args=server.args,
                source="maximus",
                enabled=server.enabled,
                connected=bool(status and status.connected),
                tools=status.tools if status is not None else 0,
                package=fetched or "",
                problem=problem,
                editable=True,
                updatable=fetched is not None,
                env_keys=tuple(sorted(server.env)),
                transport=server.transport,
                url=server.url,
                header_keys=tuple(sorted(server.headers)),
                note=note,
                max_concurrent=server.max_concurrent,
                min_gap_ms=server.min_gap_ms,
                head_allowed=head_grant(server.name, exempt),
                head_exempt=exempt,
            )
        )
        seen.add(server.name)

    # A name owned by this file was already painted above, off or not, so anything reaching here
    # is a server whose definition came from somewhere else — including the browser this build
    # assembled from what it measured, which counts as "somewhere else" only in the sense that the
    # command line is in no file at all.
    for spec in (*report.servers, *report.skipped):
        if spec.name in seen:
            continue
        # A name this build was told to remove is not listed. That is what the button asked for,
        # and the name is not lost by it: it is named in the panel's removed line with the one
        # control that puts it back, and it is in the startup veto list, so nothing is running
        # behind a row that stopped being drawn.
        if store.is_dismissed(spec.name):
            continue
        # The report is a snapshot taken at startup, and the veto list is what a click writes
        # *now*. Reading only the snapshot is how a switch on a read-only row looks broken: the
        # name is in the file, the process is closed, and the row still says it is enabled until
        # someone restarts. Discovery applies the same list before it resolves anything, so the
        # panel and the next launch agree about which servers this build refuses to start.
        # ``report.skipped`` is no longer part of that test, for the same reason it was never
        # quite right: it says this name was refused *at startup*, which stops being true the
        # moment a dismissal is brought back in a session that started with it refused.
        off = store.is_disabled(spec.name)
        status = statuses.get(spec.name)
        exempt = head_exempt(spec.name)
        entries.append(
            McpServerDefinition(
                name=spec.name,
                command=spec.command,
                args=spec.args,
                source=spec.source,
                enabled=not off,
                connected=bool(status and status.connected),
                tools=status.tools if status is not None else 0,
                package=package_spec_of(spec) or "",
                problem=(
                    (status.problem or "")
                    if status
                    else (
                        "disabled — this build does not start it"
                        if off
                        else "not started by this process"
                    )
                ),
                editable=False,
                # The one read-only row this build may update. Its command line is in no file, so
                # there is no pin to rewrite — the update installs newer packages into the tree its
                # entry point was read out of, which is why the click is guarded (ADR-088).
                updatable=spec.source == "browser",
                env_keys=tuple(sorted(spec.env)),
                transport=spec.transport,
                url=spec.url,
                header_keys=tuple(sorted(spec.headers)),
                # A row found in another tool's configuration can hold a grant too: the decision is
                # this build's to make and it is keyed by name, which is how a server this build
                # reads but never writes gets a switch of its own (ADR-092).
                head_allowed=head_grant(spec.name, exempt),
                head_exempt=exempt,
            )
        )
        seen.add(spec.name)

    # The per-tool rows come from the registry, because the registry is what saw the
    # advertisement — a definition in a file says a server may start, it does not say what that
    # server offers. A server that never connected therefore has no rows, and the panel says so
    # rather than showing an empty menu that could be read as "this server offers nothing".
    return McpSurface(
        servers=tuple(entries),
        tools=tuple(
            McpToolRow(
                server=row.server,
                tool=row.remote_name,
                effect=row.effect,
                enabled=row.enabled,
                offered=row.offered,
                reason=row.reason,
            )
            for row in (stack.registry.rows() if stack is not None else ())
        ),
        problems=(*store.problems, *worker_problems),
        path=str(store.path),
        applied=applied,
        dismissed=tuple(sorted(store.dismissed_names)),
    )


def _repaint_tool_servers(
    bus: EventBus, stack: ToolStack, surface: Callable[[], McpSurface]
) -> Callable[[str], None]:
    """The callback that makes a one-server change visible to every window.

    Two frames, because two surfaces are derived from what is connected: the tool offer the model
    was actually given, and the server list the panel edits. Publishing one and not the other
    leaves a window showing a tool whose server has just been closed — which is the moment a
    model call starts failing and nobody can say why.

    Called from the owner task, which is the only task allowed to enter and exit a session; the
    bus publish itself is synchronous, so there is nothing here that can block that task.
    """

    def repaint(name: str) -> None:
        bus.publish("tools.surface", stack.surface(), replay=True)
        # Not replayed: the server list is the state of a file, and a reconnect is handed the
        # current one by ``session.hello``. Buffering it would let an old picture land on top of
        # that one.
        bus.publish("mcp.servers", surface(), replay=False)
        log.info("mcp: %s changed — repainted the tool and server surfaces", name)

    return repaint


def _build_settings(
    config: AppConfig,
    runtime: TurnRuntime,
    *,
    voice: VoicePipeline | None,
    stack: ToolStack | None,
    memory: MemoryStore | None,
    dream: DreamScheduler | None,
    jobs: JobScheduler | None,
    queue: QueueEngine | None,
    documents: DocumentsScheduler | None,
    skills: SkillsService,
    shell: ShellService | None,
    browser: BrowserSession | None,
    provider: ProviderHandle,
    overlay: dict[str, Any],
    clock: AppClock,
    delegation: DelegationService | None,
) -> SettingsService:
    """Wire the settings service to every consumer a live patch can reach.

    A function of its own rather than a call site inside ``serve()``, because the call site is
    where this has already gone wrong. A consumer left out of an argument list is not an error:
    the patch is validated, applied to the config, logged as changed, written to the overlay, and
    never reaches the process it describes. The shell's head/headless switch did exactly that in a
    real window — the backend logged ``shell.headless=False`` twice and the chip never moved — and
    nothing that tests the service with its consumers handed to it can find it.

    Which is why ``browser`` is a required keyword here rather than an optional one: the same
    switch now governs both, and a second consumer silently left out is the same bug twice.

    ``overlay`` is required for the same reason, and it is new (ADR-051). ``serve()`` has already
    read the file and folded it into ``config`` before building anything, so the service must be
    *told* what that file held rather than reading it again: handed the patch, it reports provenance
    as "the person set this" and keeps the staged half apart; handed nothing, every staged value
    would read as a default and the panel would have no pending row to offer a restart from.
    """
    return SettingsService(
        config,
        runtime,
        overlay_path=config.paths.data_dir / "settings.json",
        overlay=overlay,
        voice=voice,
        tools=stack.runner if stack is not None else None,
        memory=memory,
        dream=dream,
        jobs=jobs,
        # Required like the scheduler above it, for this function's own reason: the live row
        # ``jobs.queue_workers`` (ADR-202) reaches the engine only through this object; handed
        # none, the patch would validate, log, reach the overlay, and change nothing.
        queue=queue,
        # Required, like the two clocks above it, for this function's own reason (ADR-165): the
        # night clock's three live rows (``schedule``, ``idle_only``, ``catch_up``) reach the
        # panel's "next re-index at …" line only through this object; left out, the hour box
        # would validate, log, write to the overlay, and leave the clock waiting on the old hour.
        documents=documents,
        # Required rather than optional, like ``browser``: the skills service always exists when the
        # files could be read, and a live patch to the context budget has to reach the object that
        # reports how many skills fit. Left out, the patch would be validated, logged, written to
        # the overlay and change nothing — the exact failure this function's docstring is about.
        skills=skills,
        shell=shell,
        browser=browser,
        # Required for the same reason as the two above it, and the case for it is larger: a patch
        # to ``llm.engine`` is validated, written to the overlay, logged as changed, and — handed
        # no handle — changes which engine *nothing*. The panel would read "ollama" while the
        # runtime kept asking Strata, which is the disagreement ADR-019 refuses to leave standing.
        provider=provider,
        # And the clock. `[clock]` is a live setting, so a service handed no clock would validate a
        # zone, write it to the overlay, log it as changed, and leave both schedulers and the job
        # store reading the zone the person had just replaced — the failure this function exists to
        # make impossible, arriving in a section nobody had wired yet.
        clock=clock,
        # The fourth arrival of that same failure (A4, 2026-11-12 audit): the `[delegation]` trio
        # in LIVE_FIELDS had no consumer, so the worker service kept enforcing the bounds startup
        # handed it while the panel promised the next delegation would get the new ones.
        delegation=delegation,
    )


def _own_servers(config: AppConfig) -> tuple[McpServerStore, BrowserProbe]:
    """The definitions this build owns, and the browser it measured on this machine.

    Every entry point that answers "what tools are there" has to read the same three sources, or
    the command that explains the tools disagrees with the process that has them. Loading the file
    is cheap and read-only; probing the browser reads the filesystem and starts nothing.
    """
    store = McpServerStore(config.paths.data_dir / "mcp_servers.json")
    # A bundle this build carries inside its own install tree is unpacked before the defaults are
    # written, and only when the defaults are about to be written (ADR-159): the same "only into a
    # file that does not exist" rule, applied to 221 MB of third-party tree rather than to three
    # lines of JSON. A file that exists is a decision someone made, and this build does not start
    # unpacking archives into a configuration it did not write. Every refusal in
    # ``stage_shipped_bundles`` is a log line and no row — a default whose tree did not land is
    # not seeded, because a default that cannot start is a broken thing on the panel.
    extra: tuple[OwnServer, ...] = ()
    if not store.path.exists():
        installed, problems = stage_shipped_bundles(config.mcp_bundles_dir)
        for problem in problems:
            log.warning("mcp servers: the shipped bundle was not staged: %s", problem)
        extra = tuple(shipped_row(row) for row in installed)
    # The shipped defaults go into a file that is not there yet, and into no other. Every entry
    # point reads the same three sources, so this one has to seed the same way the others do —
    # otherwise ``maximus mcp`` would report a different set of servers from the process that has
    # them, which is the disagreement this function exists to prevent. A write failure is a log
    # line and not a crash: a read-only data directory means the defaults are not this build's to
    # install, and the assistant still starts with whatever the machine actually declares.
    try:
        seeded = store.seed_defaults(extra)
    except McpStoreError as exc:
        log.warning("mcp servers: could not write the shipped defaults: %s", exc.message)
        seeded = ()
    if seeded:
        log.info(
            "mcp servers: %s written to %s as the shipped default — each row keeps the state "
            "this build ships it in (ADR-198: the bundled server ships on, the desktop server "
            "it only names ships off), and the tool servers panel lists every one with the "
            "command line that would run",
            ", ".join(seeded),
            store.path,
        )
    for problem in store.load():
        log.warning("mcp servers: %s", problem)
    return store, probe_browser(config)


def _mcp_report(config: AppConfig) -> int:
    """Print what this machine's tool configuration resolves to, and exit.

    Read-only, and it says so: this never starts a server, because "what would I be
    allowed to run" is a question worth asking without launching a browser. The pin
    refusal is printed as the exact line that would fix it, which is the only reason a
    refusal is useful to a human.
    """
    store, browser_probe = _own_servers(config)
    report = _discover_tools(config, store, browser_probe)
    payload = {
        "enabled": config.mcp.enabled,
        "wanted": list(config.mcp.servers),
        "read_from": list(report.read_from),
        "own_file": str(store.path),
        # Resolved to a command line and refused by name. Printed apart from `servers` because the
        # question this command answers is "what would this machine let me run", and a server the
        # user switched off is not an answer to that question — but it is the answer to the next
        # one they ask, which is why the row is still on the panel.
        "switched_off": [spec.describe() for spec in report.skipped],
        "own_servers": [
            {"name": server.name, "command": server.command, "args": list(server.args),
             "enabled": server.enabled}
            for server in store.entries()
        ],
        "browser": {
            "available": browser_probe.available,
            "runtime": browser_probe.runtime.describe() if browser_probe.runtime else None,
            "browser": browser_probe.browser.describe() if browser_probe.browser else None,
            "headed": browser_probe.headed,
            "problems": list(browser_probe.problems),
        },
        "servers": [spec.describe() for spec in report.servers],
        "problems": list(report.problems),
        "pins": config.mcp.pins,
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    if not config.mcp.enabled:
        return 1
    return 0 if report.servers else 1


def _advertised_offer(stack: ToolStack) -> list[dict[str, Any]]:
    """Every tool the connected servers advertise, offered or not, with its schema.

    Written from what the server *advertises* rather than from what survived
    classification. The tools this build refuses are exactly the ones a reviewer needs the
    schema of, and a file that omits them hides the decision being audited.
    """
    offered = {spec.name: spec for spec in stack.registry.tools()}
    entries: list[dict[str, Any]] = []
    for status in stack.hub.statuses():
        if not status.connected:
            continue
        for tool in stack.hub.advertised(status.name):
            remote, description, schema = tool_fields(tool)
            qualified = f"{status.name}_{remote}"
            spec = offered.get(qualified)
            row = stack.registry.row_for(qualified)
            entries.append(
                {
                    "server": status.name,
                    "tool": remote,
                    "name": qualified,
                    "description": description,
                    "effect": spec.effect if spec else (row.effect if row else "not offered"),
                    "confirm_first": spec.confirm_first if spec else False,
                    "offered": spec is not None,
                    # Why it is not on the offer, when it is not: the classification table, the
                    # code-execution rule, a schema that will not compile, or the person's own
                    # switch. An audit file that said only ``offered: false`` left the reader to
                    # guess which of the four, and those four want different answers.
                    "refusal": (row.reason if row else "") if spec is None else "",
                    "input_schema": dict(schema),
                }
            )
    entries.sort(key=lambda entry: str(entry["name"]))
    return entries


async def _mcp_connect(
    config: AppConfig,
    report: DiscoveryReport,
    disabled_tools: Mapping[str, Sequence[str]] | None = None,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """Start what discovery resolved, report what it advertises, and shut it down again.

    ``maximus mcp`` answers "what would this machine let me run" without launching
    anything; this answers "does the server actually answer, and what does it advertise".
    Those are different claims and the brief forbids reporting one as the other, so the
    connect path is opt-in with ``--connect`` and its output is what was measured on this
    process at this moment: protocol, version, tool count, and every classification
    refusal the registry raised.

    Returns the exit code, the payload to print and the audit entries to write. The
    printing and the file write happen in ``main``: this coroutine's job is the network,
    and a blocking ``write_text`` inside it would be a blocking call on the event loop.
    """
    # No memory store: this command reports what the *servers* advertise, and a report
    # command that opened the user's database and offered the model a way to write into it
    # would be a side effect in a read-only tool.
    stack, _ = _build_tools(config, report, None, disabled_tools=disabled_tools)
    if stack is None:
        return (
            1,
            {"servers": [], "tools": [], "problems": list(report.problems)},
            [],
        )
    problems = list(await stack.start())
    surface = stack.surface()
    entries = _advertised_offer(stack)
    # Read before the shutdown: ``connected`` is empty afterwards by design, and the exit
    # code is a statement about the run that just happened.
    connected = bool(stack.hub.connected)
    payload: dict[str, Any] = {
        "servers": [status.model_dump() for status in surface.servers],
        "tools": [offer.model_dump() for offer in surface.tools],
        "problems": problems,
    }
    # Shutdown is not optional here: a report command that leaves a browser process
    # running after it exits is a leak the user has to find in Task Manager.
    await stack.shutdown()
    return (0 if connected else 1), payload, entries


async def _dream_report(config: AppConfig, *, write: bool) -> int:
    """Run one consolidation job now, print its report, and exit.

    A dry run unless ``--write`` is given, and the payload says which one it was. The default
    is the one that changes nothing because this command reads the user's whole conversation
    history and calls the model over it: the question "what would a night of dreaming find"
    should be answerable without anyone agreeing to store the answer.

    It is a *report* command, so it does not arm a schedule, start a scheduler or connect a
    tool server — the pipeline has no tools to be given (SECURITY.md §3). What it does write
    with ``--write`` is the job row, the episodes it swept and the proposals it staged; a
    memory still only enters the store through ``[dream].auto_commit`` or a decision in the
    journal.
    """
    # Six values since this row added the queue store to the opener — and this call site was
    # still unpacking five, which is a ``ValueError`` at every ``maximus dream``, found by mypy
    # and by no test: the corpus drives the pipeline, not this CLI seam. The queue store is
    # named and unused here because the dream report has no queue to read; the name is the
    # sixth position's only honest spelling.
    _, memory, dreams, _, _queue_store, conn = _open_store(config)
    if memory is None or dreams is None or conn is None:
        print(
            "dream: unavailable — the store could not be opened (the log says why)",
            file=sys.stderr,
        )
        return 2
    # Built from the engine the configuration names, not from Strata by assumption: a person who
    # moved to Ollama locally would otherwise find that the window asks Ollama and ``dream --write``
    # quietly spends a Strata slot. Same factory as the serve path, so the two cannot disagree.
    try:
        provider = build_provider(config.llm)
    except EngineConfigError as exc:
        print(f"dream: {exc}", file=sys.stderr)
        return 2
    try:
        pipeline = DreamPipeline(
            provider=provider,
            params=generation_params(config.llm),
            memory=memory,
            dreams=dreams,
            config=config.dream,
        )
        report = await pipeline.run(dry_run=not write, requested_by="user")
        journal = dreams.counts()
    finally:
        await provider.close()
        conn.close()
    print(
        json.dumps(
            {
                "dry_run": report.dry_run,
                "auto_commit": config.dream.auto_commit,
                "journal": journal,
                "report": report.model_dump(mode="json"),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    if report.status != "completed":
        print(f"dream: {report.status} — {report.problem or report.stopped}", file=sys.stderr)
    return 0 if report.status == "completed" else 1


def _bind_loopback(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name != "nt":
        # The option means opposite things on the two platforms. On POSIX it says "this address
        # may be in TIME_WAIT from the run that just exited", which is what a restart needs. On
        # Windows it says "another socket may hold this address too", and it means that literally:
        # measured on this machine on 3.13.14, a second bind of the same 127.0.0.1 port with the
        # option set was accepted and both sockets listened, while without it the second bind was
        # refused with WinError 10048. Two listeners on one port is two backends on one database,
        # and which one the window reaches is whichever answers first.
        #
        # Dropping it on Windows does not cost the restart case: measured in the same probe, a
        # rebind of the same port after the first socket closed succeeded without the option.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    sock.set_inheritable(True)
    return sock


def serve(config: AppConfig, watch_pid: int | None = None) -> int:
    # The overlay is read here, at the very top, before a single thing is built from the
    # configuration (ADR-051). That is not a style choice. The comment at the old call site claimed
    # "the overlay is loaded before anything reads configuration" while the call sat after the
    # provider, the store, the tool list, the voice pipeline, the MCP owner, the shell, the skills
    # service, the dream clock and the job clock had all been built — which was harmless while the
    # overlay could only ever carry live settings, because those *can* be adopted late. Once the
    # panel could stage a restart-required value, the ordering became the whole feature: a staged
    # ``mcp.enabled`` or ``shell.shell_path`` read after its consumer exists is a value written to
    # the file, shown back to the person as their saved setting, and used by nothing.
    #
    # ``logging.*`` is why this sits above ``setup_logging`` rather than just above the provider:
    # the level, the file, the rotation size and the console switch are all restart-required, and a
    # launch that opened the log before reading them would open it at the wrong level and then say
    # so in it.
    overlay_path = config.paths.data_dir / "settings.json"
    overlay = overlay_patch(overlay_path, config)
    if overlay:
        config = fold_overlay(config, overlay)

    token = secrets.token_hex(32)
    log_path = setup_logging(
        level=config.logging.level,
        log_file=config.log_file,
        secrets=[token],
        max_bytes=config.logging.max_bytes,
        backup_count=config.logging.backup_count,
        console=config.logging.console,
    )
    if log_path is not None:
        # Stated before anything else is logged, because the first question after a crash
        # is "is there a record at all" — and a packaged build's stderr may go nowhere.
        log.info(
            "logs: %s (rotates at %d B, %d backups)",
            log_path,
            config.logging.max_bytes,
            config.logging.backup_count,
        )
    # The scheduled-job run log, in a file of its own so that "did the 09:00 job run, and did it
    # error" has an answer that does not mean filtering a voice capture and a hundred provider
    # warnings out of it. Attached whether or not the clock is armed: a run asked for from the
    # panel writes here too, and the file's absence would be a gap in the record rather than a
    # statement about the schedule.
    job_log_path = attach_job_log(
        config.jobs_log_file,
        secrets=[token],
        max_bytes=config.logging.max_bytes,
        backup_count=config.logging.backup_count,
    )
    if job_log_path is not None:
        log.info(
            "job log: %s (rotates at %d B, %d backups)",
            job_log_path,
            config.logging.max_bytes,
            config.logging.backup_count,
        )

    # The engine the configuration names, which is no longer necessarily Strata (ADR-050). Built
    # behind a handle so that a patch to ``llm.engine`` can point the *same* object the runtime,
    # the skills layer, the dream scheduler and the server were all handed at a new provider: every
    # consumer keeps one reference, so none of them can be left asking the engine the panel says is
    # gone. The bound is ADR-019's — the turn in flight finishes on the engine it started on.
    #
    # Refused here rather than at the first turn: an engine name with no address is a configuration
    # mistake, and a window that starts, advertises a provider and then answers every prompt with
    # "no default endpoint" is a worse report than exiting with the sentence.
    try:
        provider = ProviderHandle(build_provider(config.llm))
    except EngineConfigError as exc:
        log.error("inference: %s", exc)
        print(f"serve: {exc}", file=sys.stderr)
        return 2
    log.info(
        "inference: %s at %s, model %s%s",
        provider.engine_name,
        config.llm.resolved_base_url,
        # An empty `model` is not a missing name: it means the engine's own model list decides
        # (config.py's comment on the field). Printing nothing there read as a broken line.
        config.llm.model or "discovered from the engine",
        "" if not config.llm.api_key else " (API key from configuration)",
    )
    bus = EventBus(replay_size=config.server.ws_replay_size)

    # The clock this launch reads (ADR-136). Built once, here, and handed to everything that answers
    # "what time is it": the job store, which decides what a stored `09:00` actually means, and the
    # two schedulers further down. It is one object on purpose — `settings.py` **mutates** it when
    # the panel changes `[clock]`, and a consumer holding a copy of it would go on answering with
    # the zone the person had just stopped using, which is the same failure the live/restart split
    # exists to prevent.
    clock = AppClock(config.clock.timezone, config.clock.daylight_saving)
    if not clock.follows_the_machine:
        log.info("the app's clock is %s, not this machine's", clock.describe())

    # A conversation log that cannot be opened is reported, not fatal: the assistant still
    # works, it just will not remember. Silently running without persistence would be the
    # worse failure, so the reason goes in the log and the capability list tells the UI.
    store, memory, dreams, job_store, queue_store, store_conn = _open_store(config, clock)

    # The security journal (ADR-194) lives in the conversation log's own file — the grant
    # events are a table beside the calls they gated — so it opens exactly where the store
    # opens, over the same one connection ``_open_store``'s docstring insists on. No store
    # means no journal: grants still work, they simply go untraced, which is what the
    # capability list and the panel's refusal sentence both say out loud.
    security = SecurityStore(store_conn) if store_conn is not None else None
    if security is None:
        log.info("security journal: unavailable with the store — grants stay untraced this run")
    elif config.permissions.journal_purge_days > 0:
        # The opt-in purge (fork b of the person's decision), at startup and only there —
        # which is why the setting carries a restart reason. Every skip (off, nothing
        # journaled, the clock this store cannot vouch for) and every delete is logged by
        # ``sweep`` itself and pinned in ``tests/test_security_journal.py``; a schedule that
        # deletes is exactly where a silent branch is least acceptable.
        security.sweep(purge_days=config.permissions.journal_purge_days)

    # The tool servers Maximus owns (ADR-036) — a file in the data directory, in the same shape as
    # the standard ``mcpServers`` object, and the only place a new server can be added from the
    # UI — and the browser this build can drive (ADR-035). Both are read before anything
    # advertises a capability: neither starts a process, and what each returns is either a command
    # line built from what is on this disk or the places it looked when it found nothing.
    mcp_store, browser_probe = _own_servers(config)

    # The delegated worker (ADR-028). Resolved before discovery, because the answer decides
    # which spec the hub is handed — the guarded one with a directory, or nothing at all. Off by
    # default, and off means no process is spawned and no row is looked for.
    endpoint, engine_name = engine_endpoint_for(config)
    delegation = DelegationService(
        config.delegation, engine_endpoint=endpoint, engine_name=engine_name
    )
    if not config.delegation.enabled:
        log.info("delegation: disabled by configuration ([delegation].enabled = false)")
    elif not config.mcp.enabled:
        log.warning(
            "delegation: asked for, but [mcp].enabled is false — a worker is a tool server, so "
            "no worker was started and none will be until the tool layer is switched on"
        )

    # Tools are discovered before the runtime is built, so the runtime either has a gate
    # or has none — never a half-built one. Discovery is read-only: it reads the tool
    # configuration this machine already has and writes nothing, ever (ADR-022).
    tool_report = _discover_tools(config, mcp_store, browser_probe, delegation=delegation)

    # The shell the model may ask for (ADR-034). Built only when a person wrote
    # ``enabled = true`` in a config file, and it *discovers* which shell this machine has
    # instead of assuming one — that answer has to be settled before the tool is offered,
    # because a capability whose executable or working directory changes underneath a running
    # session is not a capability, it is a surprise. Nothing here runs a command: this decides
    # what running one would mean, and the permission table still gets the last word.
    shell: ShellService | None = None
    if config.shell.enabled:
        shell = ShellService(config.shell, data_dir=config.paths.data_dir, bus=bus)
        surface = shell.status()
        if shell.available:
            log.info(
                "shell: found %s, commands start in %s, %s by default (timeout %.0f s, output "
                "capped at %d characters)",
                surface.shell,
                shell.cwd,
                "hidden" if surface.headless else "in a visible console window",
                surface.timeout_s,
                surface.max_output_chars,
            )
        # The problems are the interesting part of this frame when the shell is missing: they
        # say which names were looked for, which is the difference between "not installed" and
        # "a path you typed that is not there".
        for problem in surface.problems:
            log.warning("shell: %s", problem)
    else:
        log.info("shell: disabled by configuration ([shell].enabled = false)")
    # The one owner of everything documents-shaped (ADR-162) — constructed HERE, before the
    # tool offer is assembled, because since ADR-163 the model's two documents tools close
    # over this same service: the panel and the model must read the identical store rows, and
    # building the drawer's owner after the offer would mean a second copy of that state for
    # the tool or no tool at all. The capability word is still extended far below, where
    # every other ``hello`` word is joined; only the construction moved, and the gate stays
    # the function in ``rag/service.py`` (store + ``[rag]`` extra — never ``rag.enabled``:
    # off is the shipped default and a closed model door needs the human surface that says
    # why). The lazy import is lazy for what it pulls in — the index job, the extractors and
    # the spawn guard, once per launch, and only when a store makes them mean anything; the
    # measured weight in that chain no longer includes ``pypdf`` (ADR-162 moved it), and this
    # file's module-scope ``.rag.qdrant`` import has carried the package's qdrant module into
    # every startup since ADR-160 anyway. The ``store_conn is not None`` test is not a new
    # condition — the gate already implies it — it is mypy's narrowing check, kept as a
    # repeated check rather than an assert so the one decision point stays visible (162).
    # The cell BOTH documents ``rag_source`` lambdas below read. ``settings`` is built further
    # down because the night clock that ``_build_settings`` consumes is itself built on the
    # documents service — a real cycle, bridged by this closure ever since ADR-161 built the
    # service early. ADR-165 moved WHEN the bridge gets crossed: ``SettingsService.__init__``
    # runs ``_apply_live``, the clock's ``apply_config`` repaints the service's surface, and
    # that surface asks this lambda for ``[rag]`` while the name still holds no value — every
    # real launch of this tree died with ``NameError: cannot access free variable 'settings'``
    # before printing a port, caught by the supervision tier (the battery's red, not a fake's).
    # Declaring the cell at ``None`` makes the bridge total: before the settings service exists,
    # ``config`` already IS the overlay-folded truth — ``serve()`` folded the overlay before
    # building anything — so answering from it answers correctly; after ``_build_settings``
    # returns, every read goes to the live service, which is what a patch must reach, since a
    # patch REPLACES the config object rather than mutating it (settings.py:1611 folds a new one
    # — closing over the launch ``config`` instead would have gone stale, the other kind of lie).
    settings: SettingsService | None = None
    documents: DocumentsService | None = None
    from .rag.service import DocumentsService, documents_capability

    documents_caps = documents_capability(
        store_present=store is not None and store_conn is not None,
        extra_present=rag_package_present(),
    )
    if documents_caps and store_conn is not None:
        documents = DocumentsService(
            # A callable, not a snapshot: host, port and collection are live settings
            # (ADR-160), and the service reads them per walk AND per model search now.
            rag_source=lambda: (settings.config if settings is not None else config).rag,
            store=DocumentsStore(store_conn),
            data_dir=config.paths.data_dir,
            bus=bus,
        )
    stack, builtin_problems = _build_tools(
        config,
        tool_report,
        memory,
        shell=shell,
        disabled_tools=mcp_store.disabled_tools,
        limits=mcp_store.limits,
        # The head gate, seeded from the same file the panel writes (ADR-092, ADR-110). Both of the
        # gate's lists travel, because the panel now writes both: ``head_allowed`` for the rows that
        # start refused, ``head_refused`` for the watched surfaces that start allowed.
        # ``BROWSER_SERVER`` is the row this build assembled itself — the window the person is
        # watching — and the desktop half of the exemption needs nothing here, because the registry
        # reads it off the ``ControlStatus`` row in the advertisement.
        headed=config.session.headed,
        head_allowed=mcp_store.head_allowed_names,
        head_exempt=(BROWSER_SERVER,),
        head_refused=mcp_store.head_refused_names,
        delegation=delegation if config.mcp.enabled else None,
        documents=documents,
        # The ledger's witness (ADR-194): the journal's own append, bound at this site so the
        # ledger never learns a store exists. ``None`` on the no-persistence path.
        grant_journal=security.append_event if security is not None else None,
    )
    for problem in builtin_problems:
        log.warning("built-in tools: %s", problem)

    # The live half of the browser capability: which way the switch is pointing now. The probe
    # above answered what the machine has; this answers what the person watching wants, and keeps
    # the two in view of each other so a chip that moved can say whether the running server moved
    # with it (ADR-035).
    browser = BrowserSession(browser_probe, bus=bus)

    # One task owns every tool-server session for the life of the process (ADR-036), because the
    # SDK's stdio transport is built on anyio cancel scopes and those are task-bound. Everything
    # that wants a server started, stopped or relaunched — the head/headless switch, a server
    # added from the panel — asks this object instead of doing it from whichever task received the
    # message, which is the difference between a restart and a hung shutdown.
    def mcp_surface(applied: str = "") -> McpSurface:
        """The server panel's paint, built from what is defined and what is running.

        ``applied`` says whether a change the person just made took effect in this process
        (``"live"``) or only on disk (``"restart"``); empty means nothing just changed and this is
        the standing state.
        """
        return _mcp_surface(
            mcp_store,
            tool_report,
            stack,
            applied=applied,
            worker_name=delegation.server or config.delegation.entry,
            worker_problems=delegation.surface_problems(),
            # Only an armed worker gets the directory sentence: a refusal already names the
            # directory it could not use, on the row's problem line.
            worker_cwd=delegation.working_directory if delegation.armed else "",
        )

    owner = (
        McpOwner(
            stack,
            on_change=_repaint_tool_servers(bus, stack, lambda: mcp_surface(applied="live")),
        )
        if stack is not None
        else None
    )

    # The public MCP registry lookup (ADR-082), built only where there is a definitions file a
    # search result could be added to: a search whose answer has nowhere to go is a control that
    # answers nothing. The address is a constant inside that object rather than a setting, and the
    # client is opened per lookup, so a process that sits idle for days holds no connection.
    mcp_catalog = RegistryCatalog() if mcp_store is not None else None

    # Skills (ADR-047): standing instructions the person keeps, one JSON file each in the skills
    # directory, managed from the panel or from the directory itself. Built before the runtime,
    # because the runtime is handed this service's hook when it is constructed and that hook is what
    # puts an activated skill into a turn. The service asks whether the inference slot is busy
    # through a lambda rather than by holding the runtime — the cycle is broken there rather than by
    # building the runtime first and patching the hook in afterwards, which would leave a runtime
    # that can exist with no skills hook in a build that says it has one.
    #
    # The files are read once, here. A hand-edit made while the app is running shows up the next
    # time the panel asks for the list, which re-reads the directory: the files are the source of
    # truth, this process's memory is a cache of them.
    skill_store = SkillStore(config.skills_dir)
    skill_store.load()
    # The fetcher is resolved here, once, and the answer is said out loud at startup (ADR-093).
    # Resolving it at launch is what makes the two restart-required keys honest — a settings patch
    # cannot repoint which program this build runs — and saying it at launch is what makes the
    # panel's refusal honest: "there is no fetcher on this machine" is a sentence the log already
    # told you, with the places it looked, before anyone pressed a button.
    skill_fetcher = SkillFetcher(config)
    log.info("skills: %s", skill_fetcher.describe())
    skills = SkillsService(
        store=skill_store,
        config=config.skills,
        provider=provider,
        params=generation_params(config.llm),
        conversations=store,
        slot_busy=lambda: runtime.active_turn_id is not None,
        bus=bus,
        fetcher=skill_fetcher,
    )
    if not config.skills.enabled:
        log.info(
            "skills: injection off ([skills].enabled = false) — the panel still lists and edits "
            "them, and turns get none"
        )
    elif skill_store.counts()["skills"]:
        log.info(
            "skills: %d skill(s) in %s, %d activated",
            skill_store.counts()["skills"],
            config.skills_dir,
            skill_store.counts()["enabled"],
        )
    else:
        # Named even when there is nothing to report, the way the clock is armed out loud: the
        # loader never creates this directory, so a person looking for it in the data directory
        # finds no trace of the layer at all. The line says where the first file lands and where
        # it is written.
        log.info(
            "skills: no skill written yet — %s is where the first one lands, "
            "and the skills panel is where it is written",
            config.skills_dir,
        )

    runtime = TurnRuntime(
        provider,
        bus,
        tools=stack.runner if stack is not None else None,
        params=generation_params(config.llm),
        system_prompt=config.system_prompt,
        health_interval_s=config.server.health_interval_s,
        perf_interval_s=config.server.perf_interval_s,
        history=store.history_for_model(DEFAULT_HISTORY_LIMIT) if store else None,
        on_turn_record=store.record_turn if store else None,
        # What the user's own past adds to a prompt. A hook rather than a dependency: the
        # runtime never learns that SQLite exists, which is what keeps a turn testable
        # without a database — and keeps the memory layer from being able to reach a turn.
        context_provider=recall_for(config.memory, memory),
        # And what the user's own activated skills add. Same shape, one difference: it takes no
        # argument, because an activated skill is not retrieved by relevance to this turn.
        skills_provider=skills.context_hook() if config.skills.enabled else None,
        # And what the clock adds (ADR-189): the bound method of this process's ONE shared
        # AppClock — the same object both schedulers and the job store read, and the object a
        # settings patch *mutates* rather than replaces. Handing over the method instead of a
        # pre-written string is what makes a live `[clock].timezone` change reach the next note;
        # the model gets today's date without paying a tool call for it.
        time_note_hook=clock.time_note,
        # And where a message's attached files are. The runtime gets ids from the wire and gets
        # names and paths back; it never sees the table, and it never decides where a file went.
        attachment_lookup=attachment_lookup_for(store),
        # And what a picture reference in an answer refers to. The same hook the store reads with,
        # so the chart on screen while the answer streams is the chart on screen when it is read
        # back.
        answer_pictures=_answer_picture_hook(config),
        # And the stop that reaches a page (ADR-140). Cancellation stops this process — the loop,
        # the stream, the call in flight — and has never reached a script already running inside a
        # browser tab. The runtime hands over the servers the cancelled turn called and gets back a
        # sentence it only logs, so it never learns that a browser exists.
        browser_stop=BrowserStop(stack.hub) if stack is not None else None,
    )

    # What this machine can do with audio, asked before anything advertises it. The probe
    # runs here rather than in the app's lifespan so that the answer is already known when
    # the first ``session.hello`` goes out — a capability list that fills in a second later
    # is a UI that draws a microphone and then discovers there is none.
    availability = _voice_probe(config)
    voice = VoicePipeline(
        config=config.voice,
        availability=availability,
        runtime=runtime,
        bus=bus,
        data_dir=config.paths.data_dir,
    )

    # Dream mode: the clock, and the pipeline it fires. Built here rather than inside the app
    # because the settings service has to be able to retune it, and because the idle question
    # it asks — "is anybody using the assistant right now?" — can only be answered by the two
    # objects that own the things a user might be using. The scheduler is not *armed* unless
    # ``[dream].enabled`` said so at launch; the journal is built either way, so a run that
    # happened while dream was on stays readable and its proposals stay decidable.
    dream: DreamScheduler | None = None
    if memory is not None and dreams is not None:
        dream = DreamScheduler(
            pipeline=DreamPipeline(
                provider=provider,
                params=generation_params(config.llm),
                memory=memory,
                dreams=dreams,
                config=config.dream,
                bus=bus,
            ),
            dreams=dreams,
            config=config.dream,
            bus=bus,
            # The single inference slot is the reason this is a question at all (ADR-001): a
            # job that starts while a turn is streaming or a microphone is open is a job that
            # took the answer the user was waiting for. ADR-202 widens the question, not the
            # answer: a queue worker streaming is the same taking, and the person's own slot
            # says nothing about it, so the probe asks the worker track too.
            idle_probe=lambda: (
                runtime.active_turn_id is None and not runtime.workers_busy and not voice.running
            ),
            # The launch's clock, not `datetime.now`. `[dream].schedule = "03:30"` is a wall-clock
            # time, and which wall is the one `[clock]` says (ADR-136); the scheduler keeps taking a
            # `now` parameter, so a test still says what time it is without waiting for 03:30.
            now=clock.now,
            # And the half that turns that wall into an instant, from the same object. A launch that
            # starts on a zone already in force never moves the clock, so no settings patch re-arms
            # it, and a scheduler left with the operating system's conversion would compare its
            # catch-up against a scheduled hour in a zone this process stopped reading at launch.
            to_utc=clock.instant,
        )

    # Scheduled jobs: the clock, and the run log it writes. Built on the same shape as dream mode —
    # here rather than inside the app so the settings service can retune it, and with the idle
    # question asked of the two objects that own what a person might be using. Unlike dream, the
    # clock is armed unless ``[jobs].enabled`` said otherwise, because the authorisation is the job
    # the person typed into the panel (ADR-045); a job turn gets the same tool registry and the same
    # approval cards as a typed one. The store is built either way, so a schedule survives being
    # switched off and stays readable in the panel that switches it back on.
    jobs: JobScheduler | None = None
    if job_store is not None:
        jobs = JobScheduler(
            jobs=job_store,
            runtime=runtime,
            config=config.jobs,
            bus=bus,
            # ADR-202's seat arithmetic counts as busy here by the same argument the dream
            # probe above carries: a scheduled run that starts while workers hold the provider
            # took an answer from whoever queued them — the queue engine itself is exempt from
            # the gate because its ceiling is its own, and this gate is the clock's.
            idle_probe=lambda: (
                runtime.active_turn_id is None and not runtime.workers_busy and not voice.running
            ),
            # The same clock the store above was handed, so the occurrence the clock waits on and
            # the instant the panel reports for it are worked out by one answer to what time it is.
            now=clock.now,
            # Both halves or neither. `AppClock.apply` reports no move when a launch writes back the
            # zone it already had, so the settings service never re-arms this scheduler, and a
            # due-check holding the operating system's conversion beside a wall clock from Tokyo
            # re-runs an occurrence that already ran on every poll until the two answers meet
            # again (ADR-136, measured 2026-11-01).
            to_utc=clock.instant,
        )

    # The conversation queue (ADR-202): the seats under which the prompts this person presses
    # "Send to jobs queue" on run. Built beside the clock and not inside it, because it is not
    # a clock — nothing in a queue has a time in it, every fact that can start a row is an
    # event — and it shares exactly two things with the scheduler: the ``[jobs]`` section it
    # reads its seat ceiling (``queue_workers``) from, and the runtime, whose new worker track
    # exists precisely so a worker never takes the inference slot the clock and the person
    # share. It needs the conversation store as well as the queue rows: a worker's exchange is
    # filed in a conversation of its own, which is what the panel's click opens — no store,
    # no rows and no filing place, so the engine is not built and ``queue.*`` says so.
    queue_engine: QueueEngine | None = None
    if queue_store is not None and store is not None:
        queue_engine = QueueEngine(
            queue=queue_store,
            conversations=store,
            runtime=runtime,
            config=config.jobs,
            bus=bus,
        )

    # The night clock for the document index (ADR-165): dream's clock on the walk the panel
    # already drives. Built here for the same reasons the other two are — the settings service
    # has to be able to retune its hour without a restart, and the idle question ("is anybody
    # using the assistant right now?", here about the CPU the embedder saturates rather than the
    # inference slot) can only be answered by the two objects that own what a person might be
    # using. Built only where the documents service was: the clock walks the same declared
    # folders, through the same single-flight ``index``, so no store or no payload means no
    # clock — one gate, the panel's, and ``documents is not None`` already implies the store
    # (the narrowing test repeats it, the 162 way, keeping the decision point visible).
    # ``enabled`` is staged by ``settings.py``: this object exists unarmed unless the launch
    # read ``[documents].enabled = true``, and no settings patch arms it.
    documents_clock: DocumentsScheduler | None = None
    if documents is not None and store_conn is not None:
        from .rag.scheduler import DocumentsScheduler as _DocumentsScheduler

        documents_clock = _DocumentsScheduler(
            service=documents,
            store=DocumentsStore(store_conn),
            config=config.documents,
            # The live retrieval section, read through the settings service like the service
            # itself reads it — one source for "does the retrieval layer answer at all".
            rag_source=lambda: (settings.config if settings is not None else config).rag,
            idle_probe=lambda: (
                runtime.active_turn_id is None and not runtime.workers_busy and not voice.running
            ),
            now=clock.now,
            to_utc=clock.instant,
        )
        # The hook, set once, here. The clock stamps its six fields onto the service's paint,
        # so ``session.hello`` and every ``documents.state`` frame carry the schedule, the two
        # live switches, the next fire and the last receipt — and the service stays the ONE
        # publisher of that frame. This is also why the clock is built after the service and
        # before the app: a paint without the hook paints the clock's fields as defaults, and
        # the first hello is a paint.
        documents.set_state_augment(documents_clock.augment)

    # The overlay is the app's own record of what the person changed in the UI, including the values
    # staged for a launch like this one. It was read at the top of ``serve()`` and folded into
    # ``config`` before the provider, the store, the tool list or any of the clocks were built, so
    # every one of them was built with those choices already in effect — and the patch is handed to
    # the service here so it can say where each value came from. Every consumer a live patch can
    # reach is handed over in one call; see `_build_settings`, which exists because leaving one out
    # is silent.
    settings = _build_settings(
        config,
        runtime,
        voice=voice,
        stack=stack,
        memory=memory,
        dream=dream,
        jobs=jobs,
        queue=queue_engine,
        documents=documents_clock,
        skills=skills,
        shell=shell,
        browser=browser,
        provider=provider,
        overlay=overlay,
        # Required, not optional, like `browser` and `skills`: `[clock]` is live, and a settings
        # service handed no clock would validate a zone, log it as changed, write it to the overlay
        # and leave both schedulers reading the zone the person had just replaced.
        clock=clock,
        # And the worker (A4, 2026-11-12 audit): the `[delegation]` trio is in LIVE_FIELDS, and
        # this function's own paragraph is right once more about a section nobody had wired -
        # left out, the three bounds would validate, log as changed, reach the overlay, and the
        # object that enforces them would keep answering with its launch snapshot. Required like
        # the two above it: `serve` always builds the service, armed or not - and the method it
        # lands on takes only the three bounds, never the worker's existence.
        delegation=delegation,
    )

    capabilities = runtime.capabilities()
    if store:
        capabilities = (*capabilities, "persistence")
        # The history panel is that same subsystem seen from the other end: ``persistence`` says
        # turns are being written down, ``history`` says there is a list of past conversations to
        # open, delete or export. Gated rather than unconditional like ``about`` because the panel
        # has nothing to paint without a store — a chip that opens a drawer saying "no
        # conversations" on a build that never writes them is a control that misdescribes the
        # machine, which is the thing capabilities exist to prevent.
        capabilities = (*capabilities, "history")
        # The security panel is the second drawer on this same subsystem (ADR-194): the grant
        # journal is a table in this same database, so the gate is the store itself and the
        # reason is the paragraph above repeated — on a build with no persistence the drawer
        # could only ever answer "this build has no grant journal", and the chip would be a
        # control that misdescribes the machine.
        capabilities = (*capabilities, "security")
    if memory is not None:
        capabilities = (*capabilities, "memory")
    if dreams is not None:
        # "There is a dream journal this UI can paint", not "dream mode is armed" — the
        # ``DreamSurface`` carries that distinction itself, and a capability that went away
        # when the feature was switched off would hide the panel that switches it on.
        capabilities = (*capabilities, "dream")
    if job_store is not None:
        # "There is a job panel this UI can paint", not "the clock is armed" — the
        # ``JobSurface`` carries that distinction itself, and a capability that disappeared when
        # the clock was switched off would hide the panel that shows what it was running.
        capabilities = (*capabilities, "jobs")
    if queue_engine is not None:
        # "There is a queue panel this UI can paint" (ADR-202). The same reasoning as the jobs
        # line above it: rows can only be painted where they can be filed, and on a build whose
        # database could not be opened the chip would be a control that misdescribes the machine.
        capabilities = (*capabilities, "queue")
    # "There is a skills layer this UI can paint", not "turns are being given a skills block" —
    # ``SkillsSurface.enabled`` carries that distinction itself, and a capability that vanished when
    # ``[skills].enabled`` was false would hide the panel that lists and edits the files.
    capabilities = (*capabilities, "skills")
    capabilities = (*capabilities, "settings", *voice.capabilities())
    # The one entry in this list that is a file rather than a subsystem, and the only one that
    # has to be: the help is a directory the package has to carry, so a build that shipped
    # without it should not offer a button that answers "no". This is a stat of the sidecar's own
    # folder — no shell, no network, nothing the operating system is asked to do — and it runs
    # once, at startup, because whether the pages are there does not change while the process is
    # alive.
    if helppages.index_page() is not None:
        capabilities = (*capabilities, "help")
    # "This sidecar answers `about.*`", unconditional like `skills` and `settings`: the panel reads
    # files every build has and needs no subsystem armed. It is a capability rather than an assumed
    # fact for one reason — a window newer than the sidecar beside it must not draw a button whose
    # command that sidecar would ignore, which is the same reason the help entry exists and the only
    # difference is that here nothing has to be found first.
    capabilities = (*capabilities, "about")
    # "This sidecar has a delegation layer", said only when someone asked for one (ADR-028). A
    # window told no such thing draws no worker row at all, which is the honest paint for a
    # capability that is off by default; a window told it *and* seeing ``armed: false`` shows the
    # refusal instead of a dead control.
    if config.delegation.enabled:
        capabilities = (*capabilities, "delegation")
    # "There is a documents layer this UI can paint" (ADR-162). Two things gate it, and each is
    # the row's own reason. The store and its connection: the panel's whole picture is store
    # data (the sources are standing intents in ``doc_sources``, the per-file verdicts are
    # ``doc_files`` rows), and a chip that opens a drawer with nothing behind it is the
    # ``history`` reason above repeated. And the ``[rag]`` extra — acceptance says a build
    # without the payload shows **no chip at all**, not a panel that cannot work; a panel whose
    # one real button can never be anything but a refusal sentence is a control that
    # misdescribes the machine. ``rag.enabled`` is NOT a gate: off is the shipped default, and
    # hiding the panel then would hide the one surface that says why the Index press was
    # refused — the ``jobs``/``dream``/``skills`` reasoning, in the browser layer's shape, with
    # ``enabled`` and ``extra_present`` riding on the ``DocumentsSurface`` itself. (The
    # service-level extra sentence stays real either way: the service can be constructed in a
    # no-extra tree, the CLI meets that sentence, and its test pins it — the chip is the
    # window's business, not the service's.) The service itself and the gate arithmetic are
    # computed **far above**, beside ``_build_tools`` — ADR-163 moved the construction there
    # because the model's two documents tools close over this same one service, and why it had
    # to move is written at that site. Only the capability word joins here, with every other
    # ``hello`` word, and it rides the one arithmetic the gate already produced: recomputing it
    # at a second site would be a second copy of one decision.
    if documents_caps:
        capabilities = (*capabilities, *documents_caps)
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=provider,
        token=token,
        capabilities=capabilities,
        allowed_origins=config.server.allowed_origins,
        # No store means no loader, which is a different thing from an empty store: the
        # server sends a transcript only when there is one to send.
        load_transcript=store.transcript_payload if store else None,
        settings=settings,
        voice=voice,
        tools=stack,
        memory=memory,
        dream=dream,
        jobs=jobs,
        queue=queue_engine,
        skills=skills,
        # ``None`` here means the config never asked for a shell, and ``hello`` then carries no
        # ``shell`` field at all — which is what keeps the status bar from drawing a control for
        # a capability this build does not have.
        shell=shell,
        # The browser this build can drive, and whether the next window will be visible. Unlike
        # ``shell`` above, this is present whenever there is a browser layer at all: a probe that
        # found nothing still has a panel to explain itself to, and ``available: false`` with the
        # places it looked in ``problems`` is a different sentence from no field at all.
        browser=browser,
        # The one task that owns every tool-server session (ADR-036), the file holding the
        # definitions the person owns, and the paint for that panel. All three are needed by the
        # socket that adds, removes or switches a server — and by the head/headless switch, which
        # relaunches the browser through this owner rather than from the task that received the
        # settings patch.
        mcp=owner,
        mcp_store=mcp_store,
        mcp_surface=mcp_surface,
        # The one seam through which the public MCP registry is asked anything (ADR-082). Present
        # exactly when there is a definitions file to add a result to, which is what makes the
        # panel's search box a control that can answer.
        mcp_catalog=mcp_catalog,
        # Where an installed MCP Bundle unpacks (ADR-154). A property, not a configuration knob:
        # ``config.py`` carries the sentence for why a bundle tree is code and not a setting a
        # person edits. Handed over unconditionally — the shipped build can install a bundle.
        mcp_bundles_dir=config.mcp_bundles_dir,
        # The resolved worker, so a window can see the capability and every reason it was
        # refused (ADR-028). Sent whether or not it armed — a person who switched delegation on
        # and sees nothing at all has no way to find out that the directory was the problem.
        # But *only when the section is on*: off is the shipped default and the contract
        # (events.py, the factory's own comment) is that a disabled build sends no field at
        # all. Handing the service over regardless made every disabled build paint "Delegation
        # is on in this build's configuration" over a default `entry` of "worker" — measured
        # in the real window 2026-10-30 by the webview probe's unarmed run, and pinned by
        # `test_hello_carries_no_delegation_field_when_the_section_is_off`.
        delegation=delegation if config.delegation.enabled else None,
        # The store the "new conversation" button moves the append target in. The same object
        # `load_transcript` reads above, so the boundary and the transcript a window paints on
        # reconnect cannot disagree about which conversation is current.
        conversations=store,
        # Where an exported conversation is written. Passed beside the store rather than derived
        # from it because the store is about rows and this is about a directory on disk — and a
        # build handed a store but no directory refuses an export and says so, instead of guessing
        # a path the person will never be told about.
        exports_dir=config.exports_dir,
        # The one owner of document walks (ADR-162), present exactly when the ``documents``
        # capability was announced above — the same object the capability promises, not a second
        # copy of the decision. ``None`` means ``hello`` carries no ``documents`` field, which is
        # what keeps a store-less build from drawing a chip whose panel could never paint.
        documents=documents,
        # The night clock beside it (ADR-165), present exactly when the service is: the app
        # arms it in the lifespan and stops it with the other clocks, and it never reaches the
        # socket on its own — its words reach the window painted onto the service's frame.
        documents_clock=documents_clock,
        # The journal the ``security.list`` answer reads (ADR-194), the same object whose
        # ``append_event`` was bound into the ledger above — one store, one writer, one
        # reader, so the panel and the act cannot disagree about what was recorded.
        security=security,
    )

    sock = _bind_loopback(config.server.bind_host, config.server.port)
    port = sock.getsockname()[1]

    print(
        json.dumps(
            {
                "port": port,
                "token": token,
                "version": __version__,
                "protocol": PROTOCOL_VERSION,
                "bind_host": config.server.bind_host,
            }
        ),
        flush=True,
    )

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            log_level="warning",
            access_log=False,
            # 64 KiB was enough for every frame this socket carried until a tool result could
            # contain a picture (ADR-070). The ceiling is *derived*, not picked: it is what the
            # picture ceilings in ``mcp/client.py`` can produce on the wire
            # (``MAX_RESULT_IMAGE_WIRE_BYTES``), so the transport can never be tighter than the
            # policy that built the frame — which is the difference between refusing an image and
            # silently dropping one the model was told was shown. Still well under uvicorn's own
            # 16 MiB default, and it is a transport limit rather than a permission: raising it
            # lets no bigger image in, it only stops a legal one from being dropped at the door.
            ws_max_size=MAX_RESULT_IMAGE_WIRE_BYTES,
            timeout_graceful_shutdown=5,
        )
    )
    log.info("Maximus backend listening on %s:%s", config.server.bind_host, port)
    # Which browser origins can reach this process is a security decision, so it is
    # stated out loud rather than left implicit.
    log.info(
        "browser origins allowed: %s",
        ", ".join(config.server.allowed_origins) or "none (native clients only)",
    )

    # The shell can be killed as badly as it can be closed, and a backend that outlives it
    # holds a loopback port and a live token with nobody left to answer for either. The
    # shell passes its own pid; this process watches it.
    watch_parent(
        watch_pid,
        lambda: setattr(server, "should_exit", True),
        poll_interval_s=config.server.parent_watch_s,
    )
    # The same graceful stop, reached from the other direction (ADR-051). The panel can stage a
    # restart-required setting and then ask for the launch that applies it; the settings service can
    # ask for the stop and cannot perform one, because this is the only place a server object
    # exists. Nothing here decides whether the stop is a restart — that is the return code below,
    # and the shell's decision to relaunch without counting a crash is the other half.
    settings.set_restart_handler(lambda: setattr(server, "should_exit", True))
    # The retrieval database, asked once, at launch (ADR-160) — and only when the section is on.
    # Off is the shipped default, and the shipped default has no database to ask about; asking a
    # person's *absent* database every launch would be noise that trains them to ignore the line
    # they need on the launch where they switched it on. Asking a present one is the silence this
    # tree refuses: this line says at launch whether the container is up, the port is the REST
    # one, and the collection exists — the same question the panel's database row asks from the
    # other end (ADR-162), asked before anyone opens a drawer, and asked on the launch where the
    # panel itself never will (the switch is off, so ``wants_database_line`` stays false). It
    # costs at most ``rag.connect_timeout_s`` — three seconds by default, and a refused
    # loopback port answers in milliseconds — and it sits after the port handshake print, so it
    # cannot delay the shell's launch. It never raises: every failure is a reason line.
    if config.rag.enabled:
        available = rag_availability(config.rag)
        if available.ok:
            log.info("retrieval: %s", available.reason)
        else:
            log.warning("retrieval: %s", available.reason)
    server.run(sockets=[sock])
    # The server has stopped, so no turn can write after this point.
    if store_conn is not None:
        store_conn.close()
    if settings.restart_requested:
        # Stated because the next launch's log is the only place this one can be followed, and
        # "why did the port change" deserves an answer in the file rather than in a guess.
        log.info(
            "exiting for the restart the panel asked for — staged: %s",
            ", ".join(sorted(settings.pending_restart())),
        )
        return RESTART_EXIT_CODE
    return 0


def _voice_report(config: AppConfig, *, load_model: bool = False, synthesise: bool = False) -> int:
    """Print what this machine can do with audio, and exit.

    A command rather than a log line to grep for, because "what does my machine actually
    have" is a question worth asking without starting an assistant — and it is the only
    place the reasons for a missing capability are printed where a human will read them
    rather than in a rotating log. Exits non-zero when nothing was found, so a script can
    ask it.

    ``--load-model`` goes one step further and *runs* the configured recogniser on one second
    of digital silence, which is the only way to tell that a bundle which reports the weights as
    present can actually load them: ``find_spec`` says the distribution is there, a directory walk
    says the weights are there, and neither has ever executed ctranslate2. It costs the model load
    (4.5 s cold, 0.6 s warm, measured) and nothing else — no microphone, no inference slot.

    ``--synthesise`` is the same question on the other direction of the audio, for the voice the
    probe certified rather than for the one the configuration names: loading an ONNX model is where
    a Piper bundle fails that passes ``find_spec`` and a directory walk, because the failure is a
    missing onnxruntime DLL and nothing short of ``PiperVoice.load`` discovers it. It speaks two
    sentences and plays nothing — a build machine is not required to have working speakers, and
    playback is the part packaging cannot break. It costs the voice load (3.7-4.1 s cold, measured)
    and about a tenth of a second per sentence.
    """
    availability = _voice_probe(config)
    report = availability.describe()
    if load_model:
        report["model_load"] = whisper_self_test(
            WhisperOptions(
                model=config.voice.whisper_model,
                language=config.voice.whisper_language,
                threads=config.voice.whisper_threads,
            ),
            data_dir=config.paths.data_dir,
            shipped_dir=availability.whisper_shipped_dir,
        )
    if synthesise:
        # The certified path, not a re-resolved directory: the probe has already searched the data
        # directory and the bundle in that order, and an engine asked to guess again could answer
        # about a different voice than the one the panel is about to be given.
        name = availability.piper_default_voice or ""
        path = availability.piper_paths.get(name)
        report["speech_self_test"] = (
            piper_self_test(voice_name=name, path=Path(path))
            if name and path
            else {"ok": False, "code": "no_voice", "detail": availability.piper_missing}
        )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    for key in ("model_load", "speech_self_test"):
        if report.get(key) is not None and not report[key].get("ok"):
            return 1
    return 0 if availability.capabilities() else 1


def _voice_probe(config: AppConfig) -> VoiceAvailability:
    """One place decides what the machine has, for the assistant and for `maximus voice` alike.

    The data directory is passed explicitly rather than left to the whisper module: the weights
    live under whichever directory this process was started with, and a probe that guessed a
    default would report "no weights" about a download the person made an hour ago.

    The voice *engine* fields go too, and for the same reason the data directory does. An HTTP
    engine is not something a machine has, it is something a configuration says, so the probe can
    only answer "is there a voice output" by asking the address the configuration named. Left out,
    `maximus voice` and the startup line would report the machine's system voice while the pipeline
    was about to build an HTTP one — a capability list lying about what the panel is set to.
    """
    return probe(
        ffmpeg_path=config.voice.ffmpeg_path,
        shell_path=config.voice.powershell_path,
        asr_engine=config.voice.asr_engine,
        # The conversation language travels to the probe because the recogniser choice depends
        # on it: a Windows install with two desktop recognisers has to be told which one this
        # conversation needs, and a probe that did not ask would certify the wrong one.
        language=config.voice.spoken_language(),
        whisper_model=config.voice.whisper_model,
        data_dir=config.paths.data_dir,
        tts_engine=config.voice.tts_engine,
        # Resolved, because the pipeline will ask that address and the probe has to be describing
        # the same one: an empty field means "the endpoint that engine uses", and a probe handed
        # the raw empty string would report "no address typed" about a configuration that named an
        # engine with a public default.
        tts_base_url=config.voice.resolved_tts_base_url,
        tts_model=config.voice.tts_model,
        asr_base_url=config.voice.resolved_asr_base_url,
        asr_model=config.voice.asr_model,
    )


def _documents_report(config: AppConfig, *, self_test: bool = False) -> int:
    """Print what this machine can do with the person's documents, and exit.

    The ``voice`` command's shape, applied to the retrieval payload (ADR-164). Two things this
    report deliberately does **not** do. It does not dial a socket: whether the person's Qdrant
    answers is `availability()`'s question, asked by the startup line and by ADR-162's panel, and a
    report command that dials cannot be run on a build machine where no database exists. And it
    imports the retrieval package at *call* time, so the report's own modules — the self-test,
    the weight census — arrive only when someone asked for a report. What that graph costs has
    since changed (ADR-162): ``rag/extract.py`` now imports ``pypdf`` inside ``_pdf_text``, where
    a PDF is actually parsed — importing pypdf measured **240.7 ms** on this machine — so the
    module-scope ``.rag.qdrant`` import at the top of this file, which pulls the package's
    modules into every startup, has carried no pypdf tax since. This command's lazy import
    stands for what it still defers: the self-test and its fixture writer, for a process that
    printed a report and exited.

    ``--self-test`` is the half ``scripts/package.ps1`` runs, and the reason it exists: a bundle can
    carry every file and still be unable to embed, so the only honest check is this executable doing
    the work. It writes nothing outside a temporary directory and touches no corpus.
    """
    from importlib.util import find_spec

    from .rag import (
        EMBEDDER_DIMENSIONS,
        EMBEDDER_MODELS,
        cache_roots,
        documents_self_test,
        package_present,
        shipped_cache_dir,
        weights_present,
    )

    model = config.rag.embed_model
    registry_name = EMBEDDER_MODELS[model]
    roots = cache_roots(config.paths.data_dir, shipped_cache_dir())
    report: dict[str, Any] = {
        "enabled": config.rag.enabled,
        "collection": config.rag.collection,
        "address": f"{config.rag.qdrant_host}:{config.rag.qdrant_port}",
        "embed_model": model,
        "registry_model": registry_name,
        "dimensions": EMBEDDER_DIMENSIONS[model],
        "extra_present": package_present(),
        "pypdf_present": find_spec("pypdf") is not None,
        "cache_roots": [str(path) for path in roots],
        "weights_found": any(weights_present(root, registry_name) for root in roots),
        "reachability": "not asked here: this command never dials a socket",
    }
    if self_test:
        report["self_test"] = documents_self_test(
            embed_model=model, data_dir=config.paths.data_dir
        )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if self_test:
        return 0 if report["self_test"]["ok"] else 1
    return 0 if report["extra_present"] and report["pypdf_present"] else 1


def _picker_report(*, self_test: bool) -> int:
    """Report the native dialog doors this build carries (ADR-195).

    ``picker`` exists because this door's ``ImportError`` sentence was the only thing any
    installed machine ever said about Tk — and it said it for a reason no tier could see: the
    PyInstaller spec carried ``tkinter`` on its ``excludes`` line from before ADR-172 opened
    the door, and an ``excludes`` line outvotes the import graph. Nothing ever asked the
    frozen sidecar whether the toolkit was there; four frozen-sidecar proofs ran, and none of
    them touches this module. So the status report is the door's cheap state — the import
    answer, NO Tk root created — and ``--self-test`` is the proof the build steps read: this
    executable creating a real root, reading both dialog callables and destroying it, showing
    nothing. It is ``voice --load-model``, ``voice --synthesise`` and ``documents
    --self-test``'s law restated at the third payload a bundle can carry without being able to
    run: executes, not merely installed. The exit code is the answer, and
    ``scripts/package.ps1`` and ``scripts/portable-probe.mjs`` treat a non-zero as "this
    bundle may not ship".
    """
    from . import ospick

    report: dict[str, Any] = {"tkinter": ospick.tk_present()}
    if self_test:
        report["self_test"] = ospick.picker_self_test()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if self_test:
        return 0 if report["self_test"]["ok"] else 1
    return 0 if report["tkinter"] else 1


def _utf8_streams() -> None:
    """Report commands emit UTF-8, whatever the console's codepage is.

    Measured on this machine: with stdout redirected, a Windows console hands Python a
    cp1252 stream, and the em dash in a problem line lands in the file as byte 0x97 — a
    report that cannot be parsed by the next tool. The payloads are written with
    ``ensure_ascii=False`` because they carry device names and page text, so the stream,
    not the payload, is what has to change.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:  # a stream that cannot be reconfigured is left alone
            continue
        with contextlib.suppress(OSError, ValueError):
            reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    _utf8_streams()
    parser = argparse.ArgumentParser(prog="maximus", description="Maximus local assistant backend")
    parser.add_argument(
        "command",
        nargs="?",
        default="serve",
        choices=["serve", "voice", "mcp", "dream", "documents", "picker"],
        help="serve the IPC surface (default), or report the audio surface (`voice`), the "
        "tool surface (`mcp`), the document-retrieval surface (`documents`), the native dialog "
        "doors (`picker`), or run one dream job now (`dream`) and exit",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="with `dream`: let the run write its job, its episodes and the proposals it "
        "stages; without it the run is a dry run that changes nothing durable",
    )
    parser.add_argument(
        "--connect",
        action="store_true",
        help="with `mcp`: actually start the resolved servers and report what they "
        "advertise, instead of only reporting what the configuration resolves to",
    )
    parser.add_argument(
        "--schemas",
        type=str,
        default=None,
        metavar="PATH",
        help="with `mcp`: implies --connect, and writes every advertised tool with its "
        "exact inputSchema and whether this build offers it to PATH",
    )
    parser.add_argument(
        "--load-model",
        action="store_true",
        help="with `voice`: load the configured speech recogniser and run it on one second of "
        "digital silence, which proves the engine executes (import, weights, inference) rather "
        "than merely being installed; costs the model load and nothing else",
    )
    parser.add_argument(
        "--synthesise",
        action="store_true",
        help="with `voice`: load the Piper voice the probe certified and synthesise two sentences "
        "without playing them, which proves the model loads (onnxruntime, weights, one chunk per "
        "sentence) rather than merely being on disk; costs the voice load and nothing else",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="with `documents`: extract the text of a one-page PDF this command wrote, then embed "
        "one sentence and check the vector's width, which proves the retrieval payload executes "
        "(pypdf, the spawn guard, onnxruntime, the staged weights) rather than merely being on "
        "disk; with `picker`: create the withdrawn Tk root, read both dialog callables and "
        "destroy it, which proves the packaged interpreter carries tkinter and its script library "
        "rather than merely importing it — no window shown, no dialog opened",
    )
    parser.add_argument("--config", type=str, default=None, help="path to config.toml")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--host", type=str, default=None)
    parser.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        metavar="ORIGIN",
        help="browser origin allowed to reach the IPC surface; repeatable (ADR-014)",
    )
    parser.add_argument(
        "--watch-parent",
        type=int,
        default=None,
        metavar="PID",
        help="exit when that pid stops existing — the shell passes its own, so a killed "
        "shell cannot leave a backend listening (MAXIMUS_PARENT_PID is the env form)",
    )
    args = parser.parse_args(argv)

    # ``--config`` is passed through, not merely accepted: a flag that is parsed and then
    # dropped loads the default file while looking like it loaded another one, which is the
    # worst kind of configuration success. A named file that is not there is refused here
    # rather than by the loader, because the loader is also used on paths that are allowed
    # to be absent (a fresh data directory, a settings overlay that has not been written).
    if args.config and not Path(args.config).is_file():
        print(f"configuration file not found: {args.config}", file=sys.stderr)
        return 2
    try:
        config = load_config(Path(args.config) if args.config else None)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    # The rename moved the default data directory (ADR-090), so a first start after an upgrade would
    # otherwise find an empty conversation log while the real one sat one directory over. It happens
    # here — before any store is opened and before the log file's path is resolved — because all of
    # those read ``config.paths.data_dir`` and they have to get the same answer. Which directory is
    # the default one, and whether anything should move at all, is the function's decision and not
    # this call site's.
    config.paths.data_dir = adopt_legacy_data_dir(config.paths.data_dir)

    # Refused rather than ignored: a flag accepted on a command that does nothing with it is
    # the configuration lie this project has already been bitten by once (`--config`).
    if args.load_model and args.command != "voice":
        print("--load-model only applies to `voice`", file=sys.stderr)
        return 2
    if args.synthesise and args.command != "voice":
        print("--synthesise only applies to `voice`", file=sys.stderr)
        return 2
    if args.self_test and args.command not in ("documents", "picker"):
        print("--self-test only applies to `documents` and `picker`", file=sys.stderr)
        return 2
    if args.command == "voice":
        return _voice_report(config, load_model=args.load_model, synthesise=args.synthesise)
    if args.command == "mcp":
        if args.connect or args.schemas:
            store, browser_probe = _own_servers(config)
            code, payload, entries = asyncio.run(
                _mcp_connect(
                    config,
                    _discover_tools(config, store, browser_probe),
                    store.disabled_tools,
                )
            )
            if args.schemas:
                offer_path = Path(args.schemas)
                offer_path.parent.mkdir(parents=True, exist_ok=True)
                offer_path.write_text(
                    json.dumps(entries, indent=2, ensure_ascii=False), encoding="utf-8"
                )
                payload["schemas"] = str(offer_path)
                payload["schemas_written"] = len(entries)
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return code
        return _mcp_report(config)
    if args.command == "dream":
        return asyncio.run(_dream_report(config, write=args.write))
    if args.command == "documents":
        return _documents_report(config, self_test=args.self_test)
    if args.command == "picker":
        return _picker_report(self_test=args.self_test)

    # The flag wins over the environment, like every other override here. A pid that is
    # not a positive integer is refused rather than ignored: a shell that meant to be
    # watched and is not would look healthy while leaving an orphan behind on exit.
    watch_pid = args.watch_parent
    if watch_pid is None:
        from_env = os.environ.get("MAXIMUS_PARENT_PID", "").strip()
        if from_env:
            try:
                watch_pid = int(from_env)
            except ValueError:
                print(f"invalid MAXIMUS_PARENT_PID: {from_env!r}", file=sys.stderr)
                return 2
    if watch_pid is not None and watch_pid <= 0:
        print(f"invalid --watch-parent: {watch_pid}", file=sys.stderr)
        return 2

    # Overrides run through the same validators as the file and the environment:
    # `--host 0.0.0.0` has to hit the loopback guard, not walk around it.
    try:
        if args.port is not None:
            config.server.port = args.port
        if args.host is not None:
            config.server.bind_host = args.host
        if args.allow_origin:
            config.server.allowed_origins = (*config.server.allowed_origins, *args.allow_origin)
    except ValidationError as exc:
        print(f"invalid option: {exc}", file=sys.stderr)
        return 2

    try:
        return serve(config, watch_pid)
    except KeyboardInterrupt:
        return 0


# The frozen sidecar's entry point is ``packaging/sidecar_entry.py``, and that is where a
# ``spawn`` child of a frozen build re-enters this program: see the ``freeze_support`` call there
# and the measured failure behind it. Nothing is needed here, because unfrozen the child never
# reaches a parser at all — it is launched as ``python -c "from multiprocessing.spawn import
# spawn_main; …"``.
if __name__ == "__main__":
    raise SystemExit(main())
