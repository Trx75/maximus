"""Runtime settings — the layer the UI can change, and the layer it cannot.

The layering rule (ARCHITECTURE.md §6) is "later wins", and THIS layer is the last one: built-in
defaults < ``config.toml`` < ``MAXIMUS_*`` environment < CLI flags < ``settings.json``. The order
is not a preference; it is what the code does — ``__main__`` calls ``load_config`` (which folds the
environment over the file), applies ``--port``, and only then calls ``fold_overlay`` over the
result, before a single thing is built from the configuration. The audit of 2026-11-12 found this
sentence stating the last two layers backwards (A10); the correction follows the code, not the old
words. A choice the person made through this module's validators is the most recent choice this
machine has, so it outranks the launcher's variables — that is the whole point of the layer.
``settings.json`` is the app's own record of choices made through a validated UI. It is a
separate file on purpose: ``config.toml`` is
the user's file, with their comments and their ordering in it, and a program that rewrites
it destroys the thing that makes it worth editing.

Two properties the whole module exists to keep:

* **Nothing partial is applied.** A patch is merged into a copy, validated as a whole
  configuration, and only then committed. A patch with one good field and one bad one
  changes nothing at all.
* **A field that cannot take effect is refused, not accepted.** ``server.port`` in a patch
  would otherwise be stored, echoed back to the UI as "saved", and ignored by the process
  that is running — the exact shape of a fake success.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, get_args, get_origin

from pydantic import BaseModel, ValidationError

from .agent.runtime import DEFAULT_SYSTEM_PROMPT, TurnRuntime
from .agent.tools import ToolRunner
from .browser.session import BrowserSession
from .clock import AppClock
from .config import AppConfig, ClockConfig, ConfigError, LLMConfig, MemoryConfig, load_config
from .delegation.service import DelegationService
from .dream.scheduler import DreamScheduler
from .events import SettingDescription, SettingSource
from .jobs.queue import QueueEngine
from .jobs.scheduler import JobScheduler
from .llm.factory import EngineConfigError, build_provider, check_engine
from .llm.registry import ProviderHandle
from .llm.types import GenerationParams
from .rag.qdrant import RagConfigError, check_rag
from .rag.scheduler import DocumentsScheduler
from .settings_help import HELP
from .shell.service import ShellService
from .skills.service import SkillsService
from .store import MemoryStore
from .voice.pipeline import VoicePipeline
from .voice.whisper import inventory, shipped_models_dir, size_status

log = logging.getLogger("maximus.settings")


#: Fields a running process adopts. A turn already streaming keeps the parameters it
#: started with — the change lands on the next turn, and the UI says so rather than
#: implying the answer on screen was produced by the new value.
LIVE_FIELDS: frozenset[str] = frozenset(
    {
        # Which engine answers, where it is asked, and with what. These four used to be
        # restart-required, with the reason "the provider connection is built at startup" — and
        # that reason was true of the build that wrote it, where one provider object was created
        # once and handed to the runtime, the tool layer, the dream pipeline and the server.
        # They are live now because of ``llm/registry.py``: those consumers hold a handle that
        # forwards to whichever provider is current, so a patch can build a new client and the
        # next turn uses it. The honest bound is the one this module has always stated — the
        # change lands on the next turn, never the one streaming — and the runtime keeps the old
        # client open until the turn that was using it ends.
        #
        # ``api_key`` is here with them because a key belongs to an endpoint: switching to a
        # different engine and being told the key has to wait for a restart would leave the panel
        # showing an engine the process cannot actually be asked at. It is masked on the way out
        # (``describe``) and redacted in the log; see ``SECRET_FIELDS``.
        "llm.engine",
        "llm.base_url",
        "llm.api_key",
        "llm.model",
        "llm.max_tokens",
        "llm.temperature",
        "llm.top_p",
        "llm.reasoning_effort",
        # The client's own bounds travel with the client: a patch to the engine rebuilds it, and a
        # patch to these rebuilds it too, so there is no half-built connection left behind.
        "llm.timeout_s",
        "llm.connect_timeout_s",
        "llm.max_retries",
        "server.health_interval_s",
        # The performance panel's poll rate. Read on the loop's next sleep, so it lands on the
        # next reading. Live for the reason the health interval is: it changes how often a
        # readout refreshes and nothing about what the process is allowed to do.
        "server.perf_interval_s",
        "logging.level",
        "system_prompt",
        # Voice timings are read per frame, so they land on the next utterance. The VAD is
        # rebuilt rather than retuned in place, which is why a segment in progress is
        # dropped — and the pipeline logs that rather than letting it look like the
        # microphone missed the question.
        "voice.vad_threshold",
        "voice.vad_open_ms",
        "voice.vad_hangover_ms",
        "voice.vad_min_speech_ms",
        "voice.max_segment_ms",
        # Which engine speaks and which one hears, with the endpoint and the key each of them is
        # asked at. These are live because the pipeline can build a new one of each: the synthesis
        # host is a process it starts and stops, and an HTTP engine is a client it constructs. The
        # cost is the same one the VAD retune already pays and says out loud — an utterance that
        # was mid-flight is dropped — and the log line names the engine the next sentence will use.
        #
        # ``asr_engine`` in particular used to be restart-required, with the reason "the recogniser
        # is chosen by the startup probe". That is still true of ``whisper`` and ``system``, which
        # the probe certified (weights on disk, a recogniser Windows has installed), and it is not
        # true of an HTTP endpoint, which needs no certification from this machine at all. The
        # pipeline rebuilds from the probe's answer for the first two and from the configuration
        # for the third, and a patch that asks for something the probe never confirmed says so in
        # the log rather than quietly keeping the old one.
        #
        # ``tts_engine`` to ``piper`` is live too, and it is the one patch here that is not free: a
        # Piper voice is 3.7-4.1 s to load (measured, both shipped voices), which the pipeline pays
        # once per engine switch and once per answer never again, because the loaded voice is kept.
        # It is still live because the alternative is restarting the app to try a voice, and the
        # person trying a voice is standing at the machine waiting to hear it.
        "voice.tts_engine",
        "voice.tts_base_url",
        "voice.tts_api_key",
        "voice.tts_model",
        "voice.tts_voice",
        "voice.asr_engine",
        "voice.asr_base_url",
        "voice.asr_api_key",
        "voice.asr_model",
        "voice.tts_rate",
        "voice.tts_volume",
        "voice.auto_speak",
        # The french speech layer is asked per sentence, at the moment the pipeline has a
        # sentence to speak — a patch lands on the next answer, in both directions (ADR-190).
        "voice.french_speech",
        # The language is read per utterance and per sentence: Whisper takes it as an argument
        # to the call rather than as something baked into the loaded weights, and the synthesis
        # host switches voice on a line of stdin. So a change lands on the next thing said, in
        # both directions, and the person testing a language should not have to restart the app
        # to hear whether it worked.
        "voice.language",
        # The wake word (ADR-048). All four are live, and none of them is a capability switch: the
        # microphone is already open by the time any of them matters (`voice.enabled` and the
        # `voice.start` command are what open it, and both stay restart-required). What they change
        # is whether a heard utterance becomes a request, which is a routing decision the pipeline
        # can retune between two utterances — and the reason to make them live rather than
        # restart-required is that the person most likely to change them is the person standing at
        # the machine, saying the wake word, finding out it heard "maximum", and wanting to add that
        # alias without closing the app.
        "voice.wake_word",
        "voice.wake_words",
        "voice.sleep_words",
        "voice.wake_timeout_s",
        # Tools. These are read per call, so a change lands on the next one; nothing
        # that decides *whether* a call may run is here — see RESTART_FIELDS.
        "mcp.max_result_chars",
        "mcp.max_rounds",
        # ADR-200: the same-call ceiling rides the same live patch — it changes how a turn ends,
        # never which calls are allowed, so the next turn reads the new number.
        "mcp.repeat_limit",
        "permissions.approval_timeout_s",
        # The audible ask (ADR-153): like the timeout beside it, these change how the question
        # reaches a person who is not looking, never what may be asked — so they land live.
        "permissions.approval_sound",
        "permissions.approval_sound_file",
        # The security journal's window (ADR-194). Live for the reason the two sound rows above
        # are live: it changes what a PANEL shows on its next read and decides nothing about what
        # may run or what is deleted — the purge row beside it is in RESTART_FIELDS precisely
        # because it does decide a delete.
        "permissions.journal_days",
        # How long a desktop call waits for the machine to go quiet (ADR-067). Live for the
        # reason the wake word above is live: the person who wants to change it is standing at
        # the machine, watching a call park, and can say "don't wait that long" without closing
        # the app. It bounds a wait, never a reach — a held call still never runs unattended.
        "mcp.desktop_wait_s",
        # Memory. These bound how much of the user's own past reaches a prompt; none of
        # them decides what the assistant is allowed to do, so they land on the next turn.
        "memory.enabled",
        "memory.recall_limit",
        "memory.recall_max_chars",
        # Dream. The limits are read per stage and per call, so a change lands on the next one;
        # a schedule change lands within the clock's poll interval. None of these decides
        # whether the job may run or whether it may write — those two are below.
        "dream.schedule",
        "dream.idle_only",
        "dream.catch_up",
        "dream.dry_run",
        "dream.token_budget",
        "dream.max_episodes",
        "dream.batch_episodes",
        "dream.max_proposals",
        "dream.max_facts",
        "dream.max_tokens_per_call",
        "dream.call_timeout_s",
        # Scheduled jobs (ADR-045). The idle gate and the catch-up rule decide *when* a run starts
        # and neither grants a capability, so they land on the clock's next pass; the two limits are
        # read when a run starts, so a change lands on the next run and not on one already holding
        # the inference slot — the same honest bound the shell's two limits follow. What decides
        # whether the clock exists at all is below. ADR-202's ``queue_workers`` joins as a live row
        # in ADR-200's posture: the engine reads the ceiling from the section on every pump, so a
        # raise lands on the next seat taken and a lower one binds the next seat too — a worker
        # already running holds the seat its row records, and stopping it by patch would be the
        # settings service breaking a running job, which no live row does to anything else.
        "jobs.idle_only",
        "jobs.catch_up",
        "jobs.max_output_chars",
        "jobs.run_timeout_s",
        "jobs.queue_workers",
        # Skills (ADR-047). All six are budgets, and a budget is read at the moment it applies:
        # the context one is read while the next turn's prompt is being built, the three distiller
        # ones when a "read this conversation" call starts, and the two fetch ones when a search or
        # a download starts. So a change lands on the next turn or
        # the next call, which is the honest bound — a prompt already assembled cannot be given a
        # shorter budget, and a model call already streaming cannot be given a smaller window.
        # None of them decides whether skills are injected at all; that is below.
        "skills.max_context_chars",
        "skills.distill_max_messages",
        "skills.distill_timeout_s",
        "skills.distill_max_tokens",
        # Downloading skills (ADR-093). Both are read at the moment a call starts, so a change lands
        # on the next search or fetch — the honest bound, and the same one the two distiller
        # timeouts above have. Neither decides *whether* a download may run or which program runs
        # it; those are launch-time, below.
        "skills.search_timeout_s",
        "skills.fetch_timeout_s",
        # Shell (ADR-034). Both bounds are read when a command is about to start, so a change
        # lands on the next command and not on one already running — which is the honest limit:
        # a process cannot be given a window after it started, and a control that implied
        # otherwise would be a promise this build cannot keep. None of these decides whether a
        # command may run, where it runs, or with which executable; those three are below.
        "shell.timeout_s",
        "shell.max_output_chars",
        # Delegation (ADR-028). The three bounds, and the same rule as the shell's two above: each
        # is read at the moment a call is about to start, so a change lands on the next delegation
        # and not on one already running — a process cannot be given a window after it started.
        # None of them decides whether a worker may run, which program it is, or where it starts;
        # those four are in RESTART_FIELDS below.
        "delegation.timeout_s",
        "delegation.max_output_chars",
        "delegation.max_per_turn",
        # The one visibility switch (ADR-035). Live for the shell for the reason above: the next
        # command gets a console or does not. For the browser it is live only if the tool server
        # can be relaunched with the other flag — which is what ``mcp/lifecycle.py`` arranges —
        # and when that is not possible the browser's own status frame says so instead of the
        # settings layer claiming a change that has not happened.
        "session.headed",
        # The clock (ADR-136). Live because both consumers of it are already live to a settings
        # patch: the dream clock re-arms when its own schedule changes (``dream/scheduler.py``
        # ``apply_config``), and the job clock re-arms the same way. A zone you had to restart for
        # would be a setting that answers "when will it run?" with the old answer for as long as
        # the panel stays open, which is the failure the live/restart split exists to avoid.
        #
        # What is *not* claimed: a job already running keeps the hour it started with, and the
        # log's own timestamps stay on the machine's clock. Neither is a restart away; both are
        # written up in the help sentence for the field.
        "clock.timezone",
        "clock.daylight_saving",
        # Retrieval (ADR-160). The address of a database this build does not start, so there is
        # no connection to rebuild: the REST tier opens one per request (``rag/qdrant.py``), and
        # a patch lands on the next request. That is not a convention copied from the engine —
        # it is the reason the person asked for these rows in the first place: the value they
        # edit when Windows reserves a port under their Docker map is a five-digit number, and
        # fixing it should not cost a restart. The api key is live for the reason
        # ``llm.api_key`` is — it belongs to an address, not to the process — and the two
        # timeouts are live the way every other timeout here is: read when a request starts.
        # What decides whether retrieval is offered at all, and which model gave the stored
        # vectors their shape, are below.
        "rag.qdrant_host",
        "rag.qdrant_port",
        "rag.api_key",
        "rag.collection",
        "rag.timeout_s",
        "rag.connect_timeout_s",
        # Night clock (ADR-165). Three of the four `[documents]` rows are live, and the reason
        # is dream's, carried whole: the clock re-arms when it is handed a new schedule
        # (``apply_config`` → ``_arm``), so the panel answers "when will this re-index run?" with
        # the new time the moment it is set, and a switch that needed a restart to mean anything
        # would be the setting this split exists to prevent. What those patches can move is
        # *when* and *whether the CPU waits* — never whether the clock exists at all, which is
        # the staged row below.
        "documents.schedule",
        "documents.idle_only",
        "documents.catch_up",
    }
)

#: Fields that need a new process, each with the reason the UI can show. A patch naming one is
#: **staged** rather than applied (ADR-051): the value is written to the overlay so the next
#: launch uses it, this process keeps reporting the value it started with, and the panel shows
#: both and offers the restart that closes the gap. What has not changed is the rule this dict
#: was written for — a field that cannot take effect in *this* process is never echoed back as
#: though it had. The reason string is on the wire because the row has to say why it is waiting.
RESTART_FIELDS: dict[str, str] = {
    # No ``llm.*`` entries. The four that used to be here — ``base_url``, ``timeout_s``,
    # ``connect_timeout_s``, ``max_retries`` — were refused on the grounds that the provider and
    # its HTTP client are built at startup. They were, and they still are; what changed is that a
    # running process can now build a second one and point its handle at it (``llm/registry.py``),
    # which is the same move ``apply_generation_params`` already made for the parameters, and it
    # carries the same bound: the turn in flight keeps the connection it started on.
    # Not ``bind_host``, ``port`` or ``allowed_origins``. Those three are the network surface of
    # this process and they are in ``REFUSED_FIELDS`` below, staged or not: a restart is a thing a
    # settings patch can ask for, so a value that decides *who may reach this socket* cannot be
    # allowed to travel through a patch on its way to a restart.
    "server.ws_replay_size": "the replay buffer is allocated at startup",
    "server.parent_watch_s": "the parent guard starts with its interval and does not re-read it",
    "logging.file": "the log handler is open",
    "logging.max_bytes": "the log handler is open",
    "logging.backup_count": "the log handler is open",
    "logging.console": "the log handlers are installed at startup",
    # Voice. `enabled` is here for a privacy reason rather than a technical one: a settings
    # patch that opened a microphone the user never touched would be a surprise dressed up
    # as a preference, so starting the mic is a command from the UI and this only decides
    # what happens at launch.
    "voice.enabled": (
        "the microphone is opened at launch; use the microphone control to start it now"
    ),
    "voice.capture_device": "the capture device is chosen when the microphone opens",
    "voice.ffmpeg_path": "capture tools are located at startup",
    "voice.powershell_path": "the voice hosts are located at startup",
    "voice.sample_rate": "the capture subprocess and the frame reader are built with it",
    "voice.frame_ms": "the frame reader and the VAD clock are built with it",
    "voice.preroll_ms": "the capture loop sizes its preroll when it starts",
    "voice.asr_timeout_s": "the recogniser client is built with its timeout",
    "voice.whisper_model": "the weights are looked for at startup and loaded on first use",
    "voice.whisper_language": "the recogniser is built with the language request",
    "voice.whisper_threads": "the model is loaded with its thread count",
    # Tools. Everything that decides *whether* a call may run is restart-required, and that
    # is a security choice rather than an implementation detail: a settings patch is a thing
    # a UI can send, and a UI that could widen the permission table mid-session would be the
    # weakest part of the system it is supposed to protect.
    "mcp.enabled": "the tool servers are started at launch",
    "mcp.servers": "which servers may start is decided before they are started",
    "mcp.pins": "a server's version is fixed before it is launched (ADR-022)",
    "mcp.classify": "the effect table is built when a server's tools are first read",
    "mcp.register_tools": "the same: it decides what is offered to the model at all",
    "mcp.connect_timeout_s": "the connection is made with it, at startup",
    "mcp.call_timeout_s": "the tool runner is built with it at startup",
    # Memory. One entry: whether the model is offered a way to write into the user's memory.
    # The bounds on how much of that memory is *read* back into a prompt are live; what the
    # model may *do* is decided before it is offered any tools.
    "memory.remember_tool": "the tool list offered to the model is built at startup",
    # Dream. Two entries, and they are the two capability questions in that block. `enabled`
    # arms a job that calls the model and reads the whole conversation history while nobody is
    # watching; `auto_commit` decides whether a memory can enter the store without anyone
    # reading it. A settings patch is a thing a UI can send, so neither is flippable from one —
    # the same reasoning that keeps `voice.enabled` and `memory.remember_tool` out of the live
    # list, and the reason both names say so in config.toml instead.
    "dream.enabled": "the dream clock is armed at launch, not by a settings patch",
    "dream.auto_commit": "whether a memory may be written unreviewed is fixed before the job runs",
    # Jobs (ADR-045). One entry, and it is the capability question in that block: ``enabled`` arms a
    # clock that calls the model while nobody is watching. Creating a job in the panel is the
    # authorisation for a run — which is why the default here is on, unlike dream mode — but a
    # settings patch arming a background caller of the model is a capability switch whose weakest
    # part is its own interface, so the clock is armed at launch and this refuses.
    "jobs.enabled": "the job clock is armed at launch, not by a settings patch",
    "jobs.log_file": "the job log handler is open",
    # Skills (ADR-047). ``enabled`` decides whether the runtime is handed a skills hook at all,
    # which is fixed when the runtime is built — the same reasoning as the two above, and the same
    # shape of refusal: a patch that could start injecting standing instructions into every turn
    # would be a capability switch whose weakest part is its own interface. ``dir`` is here because
    # the files are read at launch, and repointing the directory mid-conversation would make the
    # assistant start following a different set of instructions than the ones the panel is showing.
    "skills.enabled": "whether turns are given a skills block is fixed when the runtime is built",
    "skills.dir": "the skill files are read at launch",
    # Downloading skills (ADR-093). These two name the program this build runs when someone asks
    # for a skill from another person's repository, and the fetcher is resolved once at launch —
    # which is also what makes the refusal honest: if no fetcher was found, the panel says so from
    # startup rather than discovering it on the first click. A patch that could repoint either one
    # would be a way to run a different program on this machine without restarting anything.
    "skills.node_path": "which program a skill download runs is decided when the app starts",
    "skills.cli_path": "which program a skill download runs is decided when the app starts",
    "permissions.allow": "the permission policy is assembled at startup",
    "permissions.confirm": "the permission policy is assembled at startup",
    "permissions.deny": "the permission policy is assembled at startup",
    # The security journal's opt-in purge (ADR-194). Restart-required by the module's own law —
    # "nothing that decides whether a call may run is here [in LIVE_FIELDS]", widened to what may
    # be DELETED: the sweep runs at launch, on a clock the store can vouch for, and a settings
    # patch that could arm or disarm a scheduled delete mid-session is exactly the interface
    # weakness this table exists to refuse.
    "permissions.journal_purge_days": "the grant journal sweep runs at startup, not mid-session",
    # Shell (ADR-034). Three entries, and they are the three questions that decide what running
    # a command would *mean* on this machine: whether the model is offered one at all, which
    # executable it would be, and where it starts. All three are settled before the tool exists,
    # and a capability whose executable or working directory could be moved by a settings patch —
    # the same kind of message a page's own script can make the UI send — is a capability nobody
    # approved. The visibility switch and the two bounds above are live precisely because none of
    # them can widen what a command reaches.
    "shell.enabled": "the shell tool is offered to the model at launch, not by a settings patch",
    "shell.shell_path": "the shell executable is located at startup",
    "shell.cwd": "a command's working directory is chosen before the model is asked anything",
    # Delegation (ADR-028). Four entries, and they are the four questions that decide what a
    # worker *is* on this machine: whether one runs at all, which pinned definition line starts
    # it, which directory it starts in, and whose inference it runs on. All four are settled
    # before the process exists, and a worker whose program, directory or inference could be
    # moved by a settings patch — the same kind of message a page's own script can make the UI
    # send — is a capability nobody approved. The three bounds above are live precisely because
    # none of them can widen what a worker reaches.
    "delegation.enabled": "no worker process is started by a settings patch",
    "delegation.entry": "the worker's pinned command line is read once, at launch",
    "delegation.working_directory": "a worker's directory is resolved before it is spawned",
    "delegation.inference": "whether a worker may run at all is decided at startup",
    # Browser (ADR-035). Every one of these is baked into the command line of a server process
    # that is started once, at launch: which browser binary it opens, which runtime runs it,
    # whether its profile is written to disk, where its screenshots land. None of them can be
    # applied to a process that is already running, and a settings patch that appeared to change
    # them would be a fake success of exactly the kind this module exists to refuse.
    "browser.executable_path": "the browser is chosen before its server is started",
    "browser.channel": "the browser is chosen before its server is started",
    "browser.node_path": "the server's runtime is resolved once, at launch",
    "browser.mcp_entry": "the server's entry point is resolved once, at launch",
    "browser.isolated": "whether a browser profile is written to disk is fixed at launch",
    "browser.output_dir": "the server is started with its output directory",
    "browser.accept_consent": "the clicker is a launch flag on the browser server's command line",
    # Retrieval (ADR-160). Two entries, and they are the two questions this section cannot answer
    # twice in one process. ``enabled`` decides whether the assistant is offered a way to read
    # your documents at all — the capability question, stated and settled at launch exactly as
    # ``shell.enabled`` and ``dream.enabled`` are, and the half that becomes a tool row in
    # ADR-163. ``embed_model`` is here for a data reason rather than a security one: vectors are
    # only comparable within the model that wrote them, so an embedder that could change
    # mid-session would be a way to quietly invalidate a collection; changing it waits for a
    # restart, and re-doing the collection is a deliberate later act (ADR-161), not a side
    # effect of this patch.
    "rag.enabled": "whether retrieval is offered at all is decided before the first request",
    "rag.embed_model": "the vectors stored in the collection were written by the model at launch",
    # Night clock (ADR-165). One entry, and it is the capability question in that block:
    # ``enabled`` arms a clock that reads the person's declared folders and writes vectors into
    # their collection while nobody is watching. A settings patch is a thing a UI can send — and
    # a page's own script can make a UI send — so the clock is armed at launch and this stages.
    # Dream's and jobs' law restated for a block whose work touches the file tree: the panel's
    # tick is the authorisation, and the restart is the arm.
    "documents.enabled": "the night clock is armed at launch, not by a settings patch",
}

#: Paths no settings patch may name at all — not applied, not staged (ADR-051).
#:
#: Everything in ``RESTART_FIELDS`` is there for a reason a restart genuinely answers: the socket
#: is bound, the handler is open, the server was launched with that command line. The entries
#: below are different, in two ways that both end the same sentence.
#:
#: ``bind_host`` and ``allowed_origins`` decide *who can reach this process and from which
#: origins*, and since ADR-051 a restart is something a settings patch can ask for. Staging one
#: and then offering the restart would turn the panel's own button into the way through the
#: loopback guard — the second line of defence in docs/SECURITY.md, and the one with a test
#: asserting a patch cannot reach it at all.
#:
#: ``paths.data_dir`` and ``server.port`` are not security lines; they are values this process
#: cannot honour from a file it reads at launch. Both are refused for the same reason the rest of
#: this module refuses anything: the value would be saved, echoed back as saved, and then ignored.
#:
#: The row still appears in the panel, with the reason on it. Hiding a setting the process has
#: would leave the user finding out by editing the file and wondering why the panel never showed
#: it.
REFUSED_FIELDS: dict[str, str] = {
    "server.bind_host": (
        "who can reach this process is set in config.toml before the socket is bound, "
        "and never by the panel"
    ),
    "server.allowed_origins": (
        "which pages may open a socket here is set in config.toml before the app starts, "
        "and never by the panel"
    ),
    # Not a security line but the same shape of trap, and it is a circular one: the file a staged
    # value would be written into lives *inside* the directory that value names. Honouring it would
    # move the user's settings file out from under the path the next launch reads, and the launch
    # after that would find nothing.
    "paths.data_dir": (
        "the settings file that would hold this lives inside the directory it names — set it in "
        "config.toml or MAXIMUS_DATA_DIR"
    ),
    # The shell launches this process with ``--port 0`` and reads the port back out of the
    # handshake, so a port named here is overridden before it is used. Refusing it is honest; a row
    # that saved a value the command line then ignored is the fake success this module exists to
    # prevent, and a fixed port could also collide with something already listening and take the app
    # down at launch.
    "server.port": (
        "the shell starts this process with a port of its own choosing, so a port set here would "
        "be ignored"
    ),
}

#: Deprecated spellings, mapped to the live path they stand for and whether the value is
#: inverted on the way across.
#:
#: ADR-035 renamed ``[shell].headless`` to ``[session].headed`` and widened it from shell
#: consoles to browser windows. ``config.py`` resolves the old spelling in a ``config.toml``;
#: this is the other door the same file can come through. Without it, a ``settings.json``
#: written before the rename would be dropped by ``_adoptable`` — it is not a live path any
#: more — and the windows the user had switched on would vanish at the next launch with nothing
#: in the log to explain it. A rename that silently changes behaviour is the failure this map
#: exists to prevent, and the person who set the switch years ago is the one who would notice.
#:
#: It is a door and not a control. ``describe()`` deliberately does not list these paths: a
#: change report names the live path, so a panel that was also shown the old spelling had two
#: rows for one switch and could only ever keep one of them current.
ALIAS_FIELDS: dict[str, tuple[str, bool]] = {"shell.headless": ("session.headed", True)}

#: Paths whose **value is itself a mapping of data**, so the dotted-path machinery must stop at the
#: path and treat the whole mapping as one value.
#:
#: ``_flatten`` turns a patch into dotted leaf paths, and that is right for every field whose
#: dict is structure (``{"llm": {"temperature": ...}}`` is one setting spelled in two pieces).
#: It is wrong for a field whose dict *is* the setting: ``mcp.classify`` maps tool names to
#: tiers, and a tool name is data, not a path segment. Left to flatten, one classification becomes
#: ``mcp.classify.playwright:mystery_tool`` — a path no field table knows, refused from the panel
#: ("not a setting this build knows") and dropped by the next launch as unrecognised. That is why
#: ADR-069's ``[mcp].classify`` row could explain a hand-written line but nothing in the app could
#: ever write one, and it is what the ADR-157 picker needed fixed first.
#:
#: The rule cuts both ways, deliberately: a patch, an overlay read and the startup fold all go
#: through ``_flatten``, so one stop keeps the panel's write, ``settings.json`` and the next launch
#: spelling the same setting the same way. The whole mapping is one value — replacing it replaces
#: it whole — which is why ``mcp/server/app.py`` merges before writing, exactly as the grant pair
#: merges the lists it replaces.
#:
#: (The stop was written for one field and the disease had a second patient. ``mcp.pins`` —
#: listed restart-patchable right beside ``mcp.classify``, its keys SERVER names — flattened into
#: ``mcp.pins.windows-mcp``, so every door refused it its own way: a patch raised "not a setting
#: this build knows", and a hand-written pin was dropped by the launch filter as unrecognised,
#: while ``mcp/discovery.py``'s own advice says to pin in ``[mcp].pins``. A6, 2026-11-12 audit.)
DICT_VALUE_FIELDS: frozenset[str] = frozenset({"mcp.classify", "mcp.pins"})

#: The order ``describe()`` walks the ``voice.`` rows in, and why that is not ``sorted()``.
#:
#: Row order is on the wire — the panel renders what it is handed — so this is a backend
#: decision and not a stylesheet one. Alphabetical order inside ``voice.`` put the *name* a
#: remote recognition endpoint is asked for (``voice.asr_model``, whose shipped default reads
#: ``whisper-1``) fourth of the thirty-three voice rows, and the picker for the weights this
#: machine loads (``voice.whisper_model``) thirty-second, under the TTS, VAD and wake-word
#: rows. Measured in a real drawer on 2026-11-04: **28 rows and 1 594 px** between the two,
#: with 0 px of the picker inside the viewport. The author stopped at the first row that said
#: whisper (ADR-144).
#:
#: So the recognition rows travel together, in the order the questions are answered: which
#: engine, then what it is asked for, then the weights on this machine. Two properties are
#: pinned by tests in ``tests/test_settings.py``: the list covers every ``voice.`` path
#: exactly once, and no section other than ``voice.`` moves — ``voice.`` sorts as one
#: contiguous run, so re-ordering inside it cannot shift a pixel of any other section. A path
#: missing from this list is not a hidden row: ``described_paths()`` appends whatever it did
#: not place, so the worst a stale list can do is put a row in the wrong place, and the
#: coverage test is what makes that state impossible to reach quietly.
VOICE_ORDER: tuple[str, ...] = (
    # the microphone, in the order it is stood up
    "voice.enabled",
    "voice.capture_device",
    "voice.ffmpeg_path",
    "voice.powershell_path",
    "voice.sample_rate",
    "voice.frame_ms",
    "voice.preroll_ms",
    # then the recogniser: the engine, what the endpoint is asked for, and the local weights next
    "voice.asr_engine",
    "voice.asr_base_url",
    "voice.asr_api_key",
    "voice.asr_model",
    "voice.whisper_model",
    "voice.whisper_language",
    "voice.whisper_threads",
    "voice.asr_timeout_s",
    # then the language of the conversation and the boundaries of an utterance
    "voice.language",
    "voice.vad_threshold",
    "voice.vad_open_ms",
    "voice.vad_hangover_ms",
    "voice.vad_min_speech_ms",
    "voice.max_segment_ms",
    # then the wake words, and finally the speaker
    "voice.wake_word",
    "voice.wake_words",
    "voice.sleep_words",
    "voice.wake_timeout_s",
    "voice.tts_engine",
    "voice.tts_base_url",
    "voice.tts_api_key",
    "voice.tts_model",
    "voice.tts_voice",
    "voice.tts_rate",
    "voice.tts_volume",
    "voice.auto_speak",
    "voice.french_speech",
)


def described_paths() -> tuple[str, ...]:
    """Every describable path, in the order the settings surface draws it.

    ``voice.`` comes out in ``VOICE_ORDER``; every other section stays alphabetical, in the
    same slot alphabetical order put it in. The whole tuple is one contiguous ``voice.`` run
    spliced into an otherwise sorted list, which is what lets a test assert that no other
    section moved.
    """
    every = LIVE_FIELDS | set(RESTART_FIELDS) | set(REFUSED_FIELDS)
    placed = tuple(p for p in VOICE_ORDER if p in every)
    forgotten = sorted(p for p in every if p.startswith("voice.") and p not in VOICE_ORDER)
    around = tuple(sorted(p for p in every if not p.startswith("voice.")))
    # ``voice.`` sorts as one run, so the split point is the first path that sorts at or after it.
    cut = next((i for i, p in enumerate(around) if p > "voice."), len(around))
    return around[:cut] + placed + tuple(forgotten) + around[cut:]

#: Paths whose value is a credential. Three rules follow from this list and nowhere else:
#: ``describe`` never puts the value on the wire, ``update`` never writes it to a log line, and
#: the panel renders the row as a password field with a "replace it" placeholder instead of a
#: text box holding the key.
#:
#: What is *not* changed is where the value is kept. A key set in the panel goes into
#: ``settings.json`` under the data directory in plain text, because that file is the only place
#: this application has to remember a value across launches; the alternative is an OS credential
#: store, which is a dependency and a platform assumption this build does not make. The data
#: directory is the user's own, on the user's own machine, and the file already holds the shape
#: of their conversation. Saying so out loud is the honest half; the other half is that the value
#: never leaves that file for a log, a frame or a page.
SECRET_FIELDS: frozenset[str] = frozenset(
    {"llm.api_key", "voice.tts_api_key", "voice.asr_api_key", "rag.api_key"}
)


def mask_secrets(changed: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Split a change report into what may go on the wire, and which credentials are now set.

    ``ChangeReport.changed`` holds the real values because the consumers of it are in this process.
    The frame is not one of them: without this, a key typed into the panel would travel back to the
    page that asked for it — the same document ``describe`` deliberately never hands it to. The page
    is still entitled to know that a key is now stored, and saying so needs a list of paths, not a
    value and not a length.
    """
    masked: dict[str, Any] = {}
    now_set: list[str] = []
    for path, value in changed.items():
        if path not in SECRET_FIELDS:
            masked[path] = value
            continue
        masked[path] = ""
        if value:
            now_set.append(path)
    return masked, tuple(sorted(now_set))


@dataclass(frozen=True)
class ChangeReport:
    """What a patch actually did.

    ``persisted`` is part of the result rather than implied by it: a change that is live in
    this process but could not be written to disk is a different outcome, and the UI has to
    be able to say which one happened.

    ``staged`` (ADR-051) is the other half of "what actually happened" once a restart-required
    setting is editable. A patch can change some rows now and stage others for the next launch;
    reporting both in one dict would tell the user that ``shell.enabled`` took effect in a process
    that is still running without it. So the two outcomes are named apart, and the panel can say
    "applied" over one row and "waiting for a restart" over the other.

    ``pending`` is not this patch's result but the whole set waiting for a restart, after it. It is
    on the report because a delta cannot express a withdrawal: putting a row back to what the
    process is already running with clears that row's staged value and changes nothing else, so a
    frame naming only what this patch staged would leave every other window — and this one — still
    showing a value that is no longer staged, and still offering a restart for it. The pending set
    is state, so it travels as a whole surface, the way every other surface in this protocol does.
    """

    changed: dict[str, Any]
    persisted: bool
    staged: dict[str, Any] = field(default_factory=dict)
    pending: dict[str, Any] = field(default_factory=dict)


class SettingsError(ValueError):
    """A patch was refused. ``fields`` names every offending path."""

    def __init__(self, message: str, fields: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.message = message
        self.fields = fields


def generation_params(llm: LLMConfig) -> GenerationParams:
    """The one place generation parameters are assembled, so the UI and the CLI agree."""
    return GenerationParams(
        model=llm.model,
        max_tokens=llm.max_tokens,
        temperature=llm.temperature,
        top_p=llm.top_p,
        reasoning_effort=llm.reasoning_effort,
    )


def _literal_members(annotation: Any) -> tuple[str, ...]:
    """The string members of a ``Literal``, through any ``| None`` wrapping.

    Read off the schema rather than written into a list here, for the reason every other part of
    this module reads it: a picker that names its own values can disagree with the field it is
    editing, and the disagreement is only ever found by a patch being refused. The order is the
    declaration's order, which is why ``config.py`` lists ``strata`` first — the panel offers the
    default first, and the default is the one this build was measured against.
    """
    found: list[str] = []
    for arg in get_args(annotation):
        if isinstance(arg, str):
            found.append(arg)
        elif arg is not type(None):
            found.extend(_literal_members(arg))
    return tuple(dict.fromkeys(found))


def options_for(path: str) -> tuple[str, ...]:
    """The values a setting accepts, or ``()`` when it takes anything.

    Only ``Literal`` fields answer. A free-text field like ``llm.base_url`` gets no list, and the
    panel then renders a text box — which is the right control for an address and the wrong one
    for an engine name, and the difference is the schema's to decide, not the page's.
    """
    parts = path.split(".")
    if len(parts) != 2:
        return ()
    section, field = parts
    # ``AppConfig.llm`` is not a thing to read: pydantic keeps the fields in ``model_fields`` and
    # leaves nothing of the annotation on the class. The section's model is therefore reached
    # through the *field's* annotation, which is the same object the patch is validated against.
    section_info = AppConfig.model_fields.get(section)
    if section_info is None:
        return ()
    model = section_info.annotation
    if not isinstance(model, type) or not issubclass(model, BaseModel):
        return ()
    info = model.model_fields.get(field)
    return () if info is None else _literal_members(info.annotation)


def is_sequence(path: str) -> bool:
    """Whether the setting at ``path`` is a list of strings, read off the schema.

    The same walk ``options_for`` does, for the same reason: which rows are lists is the schema's
    decision, and a list of paths written in this module is a list that can disagree with
    ``config.py``. Today it answers true for the wake and sleep words, the two tool-server lists
    and the three permission lists.

    It exists because a list can arrive as text. A client that marshals a row as a box of text —
    which is what the settings panel does for every row that is not a switch or a picker — sends
    ``"maximus, maximum"``, and pydantic answers a string handed to a ``tuple[str, ...]`` with
    "Input should be a valid tuple". Measured 2026-10-19 on the panel's own wake-word row: the box
    showed ``["maximus"]`` and the patch sent that string, so the row reported "not changed —
    invalid value" and the setting could not be changed from the interface built to change it.
    """
    info = _field_info(path)
    return info is not None and _string_sequence(info.annotation)


def _field_info(path: str) -> Any:
    """The schema's own description of one ``section.field`` path, or None if it names no field.

    The walk ``options_for`` and ``is_sequence`` both do, lifted out so the three questions asked of
    the schema — what may I pick, is this a list, can this be unset — cannot drift apart from each
    other or from ``config.py``.
    """
    parts = path.split(".")
    if len(parts) != 2:
        return None
    section, field = parts
    section_info = AppConfig.model_fields.get(section)
    if section_info is None:
        return None
    model = section_info.annotation
    if not isinstance(model, type) or not issubclass(model, BaseModel):
        return None
    return model.model_fields.get(field)


def accepts_none(path: str) -> bool:
    """Whether the setting at ``path`` is allowed to be unset, read off the schema.

    Five paths answer true today: ``llm.top_p``, ``jobs.log_file``, ``skills.dir``,
    ``logging.file`` and the tool-server ``config_file``. Every one of them means "the default
    location" or "the engine's own value" when it is None, which is why an empty box on those rows
    is a request to go back to the default and not a request to store nothing.
    """
    info = _field_info(path)
    if info is None:
        return False
    return type(None) in get_args(info.annotation)


def _string_sequence(annotation: Any) -> bool:
    """True for ``tuple[str, ...]`` and ``list[str]``, false for anything else including ``str``."""
    if get_origin(annotation) not in (tuple, list):
        return False
    args = [arg for arg in get_args(annotation) if arg is not Ellipsis]
    return bool(args) and all(arg is str for arg in args)


def _split_list(text: str) -> list[str]:
    """A comma-separated string as the list of strings the field expects.

    The spelling is not invented here: it is what ``config.toml`` writes for these fields and what
    the two environment variables that already carry lists accept (``MAXIMUS_MCP_SERVERS``,
    ``MAXIMUS_ALLOWED_ORIGINS`` in ``config._apply_env``). Blank entries are dropped, because a
    trailing comma is how a list is typed by hand and an empty phrase in the wake-word list would
    match every utterance — the same rule ``voice.wake._phrases`` applies to the phrases it is
    given.
    """
    return [item.strip() for item in text.split(",") if item.strip()]


def _lists_from_text(flat: dict[str, Any]) -> dict[str, Any]:
    """One patch, with any list setting that arrived as text turned into the list it names.

    Both doors a patch comes through use this — ``update`` for a live client, ``fold_overlay`` for
    the ``settings.json`` a launch reads — so the two cannot disagree about what the same file
    means.
    A value that is already a list is left exactly as it is.
    """
    return {
        path: _split_list(value) if is_sequence(path) and isinstance(value, str) else value
        for path, value in flat.items()
    }


def _empties_to_none(flat: dict[str, Any]) -> dict[str, Any]:
    """One patch, with an emptied box on an optional row read as "unset it".

    The settings panel renders every row that is neither a switch nor a picker as a box of text,
    and the way a person clears a box is to delete the text. Measured before this rule, that empty
    string went three different ways, and only one of them was survivable:

    * ``llm.top_p`` was refused — ``invalid value … Input should be a valid number, unable to parse
      string as a number`` — so the row that exists to let the engine's own default back in could
      not be cleared from the interface built to change it.
    * ``logging.file``, ``jobs.log_file`` and ``skills.dir`` were **accepted**, because pydantic
      happily builds a ``Path`` from the empty string, and the stored value came out as
      ``PosixPath('.')`` / ``WindowsPath('.')``. A log path of ``.`` is a directory, and a skills
      directory of ``.`` is the folder this process happens to have been started in — for an
      installed build, the install directory, where the skill files would then be written.

    Only a field whose own annotation accepts ``None`` is translated, and every such field means
    "the default" when it is None. An empty string on a row that is not optional stays an empty
    string, and stays whatever the schema makes of it.
    """
    return {
        path: None if isinstance(value, str) and not value.strip() and accepts_none(path) else value
        for path, value in flat.items()
    }


def _same(value: Any, current: Any) -> bool:
    """Whether a patch's value is the value this process already runs with.

    A list and a tuple of the same words are one setting, and this comparison has to know it. The
    configuration holds ``tuple[str, ...]`` while a patch carries a list — from the panel, from
    ``settings.json``, or from ``_lists_from_text`` — and ``["playwright"] == ("playwright",)`` is
    simply False in Python. Measured 2026-10-19 before the fix: putting ``mcp.servers`` back to the
    one server it already had staged ``['playwright']`` and left the restart banner standing over a
    change that changed nothing, which is the exact case that rule exists to withdraw.
    """
    if isinstance(value, (list, tuple)) and isinstance(current, (list, tuple)):
        return list(value) == list(current)
    return bool(value == current)


def option_notes_for(path: str, config: AppConfig) -> dict[str, str]:
    """One sentence per option, for the rows where "the value is accepted" is not the whole answer.

    Only the Whisper sizes answer today, and they are the case that made the field necessary: all
    five sizes are *accepted*, two of them have weights on this machine, and a picker that showed
    the bare names would offer a 1.5 GB download exactly like it offered a setting. The note is
    what the process found by looking at the disk — the page never calls a size available because
    it read a name off a schema.
    """
    if path != "voice.whisper_model":
        return {}
    return {
        entry.name: entry.note
        for entry in inventory(
            data_dir=config.paths.data_dir, shipped_dir=shipped_models_dir()
        )
    }


def effective_for(path: str, value: Any) -> Any:
    """What this process really uses, for the rows whose stored value is only a placeholder.

    ``system_prompt`` is the path that made the field necessary. An empty prompt means "use the
    built-in wording", and that is resolved in the runtime (``prompt or DEFAULT_SYSTEM_PROMPT``,
    ``agent/runtime.py``), so the row arrived holding ``""`` and the panel drew a blank box in place
    of six sentences of standing instruction. To change one word of the shipped prompt a person had
    to write the whole prompt from memory, and there was no way back short of clearing the field by
    hand and hoping that meant the same thing.

    It is *not* folded into ``value``, and that is the whole design of the field. An empty prompt is
    the state "no override": overwrite it with the built-in text and ``source`` starts claiming a
    person chose what the build ships, and a patch that changes nothing starts reporting a change.

    Every other path answers ``None`` — including every secret, which is why this is a named path
    list and not a general rule.
    """
    if path == "system_prompt":
        return str(value) or DEFAULT_SYSTEM_PROMPT
    return None


def restore_for(path: str, value: Any) -> Any:
    """The patch that puts a row back on what this build ships with, or ``None`` if it is there now.

    Sent only when the row is *off* the built-in value, so the panel cannot draw a control that
    would do nothing — and so the page never has to know that clearing the prompt is how the
    built-in wording comes back. That is a fact about this setting's placeholder, held here beside
    the placeholder.
    """
    if path == "system_prompt":
        return "" if value else None
    # The two clock rows. The way back is the pair this build ships: the literal pair in
    # `config.py` — `""` (the zone this machine already has) with the daylight switch off. A row
    # holding a written zone gets that empty box back as its patch; a row already on the default
    # gets None, so the panel draws no control that would do nothing. The default is read off the
    # schema so this line and that literal cannot drift apart.
    if path == "clock.timezone":
        default = ClockConfig.model_fields["timezone"].default
        return default if value != default else None
    if path == "clock.daylight_saving":
        default = ClockConfig.model_fields["daylight_saving"].default
        return default if value != default else None
    return None


def warning_for(
    path: str, config: AppConfig, value: Any, pending_value: Any, has_pending: bool
) -> str | None:
    """Why the value this row holds is one this machine cannot act on yet, or None.

    The Whisper size was the row that needed it, and the two wake-word lists joined it for the same
    reason: a value can be accepted, saved and about to be used, and still be one the machine cannot
    act on.

    A size can be perfectly valid — accepted by the
    schema, saved to ``settings.json``, loaded by the next launch — and still be a size nobody has
    downloaded, which is a state the person has to be told about *before* the microphone goes quiet
    on them. The product will not fetch weights by itself (``voice.whisper.load_model`` passes
    ``local_files_only=True`` for exactly that reason), so the row says what is missing and names
    the command or the directory that fixes it.

    Three rules keep the sentence true:

    * it is about the value that will be in force — the staged one when something is staged, since
      that is the value the person is deciding about;
    * it is silent when Whisper is not what will hear you (``asr_engine`` of ``system``, ``openai``
      or ``none``), because a complaint about weights nobody will load is noise that buries the
      problem lines that matter;
    * it is the same sentence the startup probe logs, from the same ``voice.whisper.size_status``
      call, so the panel cannot promise a fix the log then contradicts;
    * and for the phrase lists it is silent while ``[voice].wake_word`` is off, because those words
      are not read at all then and a warning about a switch that is not on is noise.
    """
    if path not in ("voice.whisper_model", "voice.wake_words", "voice.sleep_words"):
        return None
    voice = config.voice
    chosen = pending_value if has_pending else value

    if path != "voice.whisper_model":
        # An empty phrase list is a value the schema accepts and a microphone that stops answering.
        # ``voice.wake._phrases`` drops blank entries on purpose — an empty phrase would match every
        # utterance — so an empty *list* matches nothing: no phrase arms the microphone, or nothing
        # puts it back to sleep. The panel's box can produce one by being cleared, which is why the
        # row says what clearing it does before the person finds out by talking to the machine.
        if not voice.wake_word or not isinstance(chosen, (list, tuple)) or chosen:
            return None
        if path == "voice.wake_words":
            return (
                "the wake-word switch is on and this list is empty, so no phrase arms the "
                "microphone: speech input stays in standby whatever the room says"
            )
        return (
            "the wake-word switch is on and this list is empty, so nothing puts the microphone "
            + (
                "back to sleep, and [voice].wake_timeout_s is 0 — it stays armed until you say "
                "a phrase that is not on this list"
                if voice.wake_timeout_s <= 0
                else f"back to sleep — it returns to standby on its own after "
                f"{voice.wake_timeout_s:g} s of silence"
            )
        )

    if voice.asr_engine not in ("auto", "whisper"):
        return None
    if not isinstance(chosen, str) or not chosen:
        return None
    usable, why = size_status(
        chosen, config.paths.data_dir, shipped_dir=shipped_models_dir()
    )
    if usable:
        return None
    lead = (
        f"the next launch would use Whisper {chosen}"
        if has_pending
        else f"speech input is set to Whisper {chosen}"
    )
    # What happens in the meantime is a different sentence per engine, and the difference is the one
    # the person is really asking about: `auto` still hears you, through the recogniser Windows
    # installed; a pinned `whisper` has nothing to fall back to and the microphone answers nothing.
    tail = (
        "until the weights are there, speech input will not answer at all — "
        "[voice].asr_engine is pinned to whisper and there is no fallback"
        if voice.asr_engine == "whisper"
        else "until they are there, speech input keeps using the recogniser Windows has installed"
    )
    return f"{lead}: {why}. {tail}"


def _named(path: str, value: Any) -> str:
    """How one changed setting is named in a log line. A credential is named by its length only.

    The log is written to a file under the data directory and is copied into bug reports, and a
    line that prints ``llm.api_key='sk-…'`` puts the key somewhere the person never chose to put
    it — while still being the line that explains why the engine changed. Both halves survive:
    the path, and enough about the value to know what happened to it.

    A credential's name is written with a space where the ``=`` would be, and that is not style.
    ``diagnostics/logging_setup.py`` scrubs anything shaped like ``api_key=…`` off every rendered
    line as a last resort, and it is meant to stay dumb — it cannot tell a key from a sentence
    *about* a key. This is the one place that knows the field is a credential and has already
    decided what may be said about it, so it says it in a shape that survives. Measured cost of
    the collision, from the engine probe's first run: the line reached the file as
    ``llm.[redacted] 24 characters>``.
    """
    if path not in SECRET_FIELDS:
        return f"{path}={value!r}"
    text = "" if value is None else str(value)
    # ``empty``, not ``unchanged``: this function sees the new value only, and a patch that
    # clears a key is a change — writing "unchanged" there would be the one sentence the log is
    # not entitled to say.
    return f"{path} empty" if not text else f"{path} set ({len(text)} characters)"


#: The configuration a provider was built from, reduced to the fields that go into building it.
#: Compared by value so ``_apply_live`` — which runs on every patch, and on startup, and on the
#: overlay read-back — rebuilds the client only when the connection actually changed.
ENGINE_FIELDS: frozenset[str] = frozenset(
    {
        "llm.engine",
        "llm.base_url",
        "llm.api_key",
        "llm.model",
        "llm.timeout_s",
        "llm.connect_timeout_s",
        "llm.max_retries",
    }
)

#: Every ``[rag]`` path, so a patch naming *any* of them re-checks the address the whole section
#: describes. ``check_rag`` parses without connecting (the same no-network bound as
#: ``check_engine``, and for the same reason stated there); which of the eight fields moved is
#: beside the point — the address is one fact spelled over two rows, and a section that changed
#: anywhere is worth re-reading whole.
RAG_FIELDS: frozenset[str] = frozenset(
    {
        "rag.enabled",
        "rag.qdrant_host",
        "rag.qdrant_port",
        "rag.api_key",
        "rag.collection",
        "rag.embed_model",
        "rag.timeout_s",
        "rag.connect_timeout_s",
    }
)


def _engine_key(llm: LLMConfig) -> tuple[Any, ...]:
    # The key counts only for an engine that is *built* with one (``llm/factory.py``): Strata takes
    # no credential, so a patch that edits ``llm.api_key`` while staying on Strata changes nothing
    # about the connection and must not tear down the client the next turn would reuse.
    return (
        llm.engine,
        llm.resolved_base_url,
        llm.api_key if llm.engine != "strata" else "",
        llm.model,
        llm.timeout_s,
        llm.connect_timeout_s,
        llm.max_retries,
    )


def recall_for(
    memory: MemoryConfig, store: MemoryStore | None
) -> Callable[[str], str] | None:
    """The recall hook a runtime should be given, or ``None`` when nothing should be recalled.

    Assembled here for the same reason ``generation_params`` is: the CLI and the server must
    hand the runtime the same thing, and a setting that is honoured by one and not the other
    is a panel that lies. Returning ``None`` rather than a function that returns "" keeps the
    runtime's "no memory layer" path identical to its "memory off" path — one code path, not
    two that can drift.

    The store outliving ``enabled`` is deliberate: turning recall off stops the assistant
    *using* what it holds, and the explorer, the corrections and the export keep working, so
    a user can switch it off and still see and delete what was stored while it was on.
    """
    if store is None or not memory.enabled or memory.recall_limit <= 0:
        return None

    def recall(text: str) -> str:
        return store.recall_block(
            store.related(text, limit=memory.recall_limit),
            max_chars=memory.recall_max_chars,
            # Only the active half of an unresolved contradiction is ever recalled, so a turn
            # about a contested attribute would otherwise be handed one side of an open
            # question and no sign that the other exists.
            contested=store.contested(),
        )

    return recall


def _resolve_aliases(flat: dict[str, Any], *, origin: str) -> dict[str, Any]:
    """Rewrite deprecated setting names onto the live path they now stand for.

    Both doors use this: a settings patch from the UI, and the ``settings.json`` read back at
    launch. The rewrite happens *before* the live/restart classification so an old name is never
    judged by the rules of a field it no longer is, and the rename is logged once — a person
    reading the log after a behaviour change should find the sentence that explains it.

    A patch that names both spellings with values that disagree is resolved in favour of the
    current name and reported, rather than resolved by whichever key the parser happened to
    reach last.
    """
    out = dict(flat)
    for old, (new, invert) in ALIAS_FIELDS.items():
        if old not in out:
            continue
        raw = out.pop(old)
        translated = _as_bool(raw, old)
        if invert:
            translated = not translated
        if new in out:
            if out[new] != translated:
                log.warning(
                    "%s names both %s=%r and %s=%r, which are one switch spelled twice and ask "
                    "for opposite things; %s is used and %s is ignored",
                    origin,
                    old,
                    raw,
                    new,
                    out[new],
                    new,
                    old,
                )
        else:
            out[new] = translated
            log.info(
                "%s was renamed to %s (ADR-035): %s=%r in %s is read as %s=%r",
                old,
                new,
                old,
                raw,
                origin,
                new,
                translated,
            )
    return out


def _as_bool(value: Any, path: str) -> bool:
    """A boolean a settings source can actually carry, or a refusal naming the path.

    Inverting an alias means knowing the value is a boolean *before* the config model sees it:
    ``not "false"`` is ``False``, which is the opposite of what the file said. So the accepted
    spellings are decided here, and anything else is refused with the field in the message
    instead of being inverted into a wrong answer.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "1", "yes", "on"}:
            return True
        if text in {"false", "0", "no", "off"}:
            return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise SettingsError(f"{path} must be true or false, not {value!r}", (path,))


def _flatten(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """A nested patch as dotted leaf paths — stopping whole at :data:`DICT_VALUE_FIELDS`.

    Without the stop, a mapping whose keys are data (``mcp.classify``'s tool names) becomes a
    separate unknown path per key, refused on the way in and dropped on the way back out. With
    it, one such setting is one leaf, and every reader here — validation, ``_set``, the overlay
    write, ``_source``, ``_adoptable`` and the startup fold — agrees on that shape.
    """

    flat: dict[str, Any] = {}
    for key, value in data.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict) and path not in DICT_VALUE_FIELDS:
            flat.update(_flatten(value, f"{path}."))
        else:
            flat[path] = value
    return flat


class SettingsService:
    """The live configuration, its provenance, and the overlay that persists user changes.

    The service owns the *current* ``AppConfig``; consumers read what they are handed rather
    than reaching into it, so a change is one explicit call per consumer.
    """

    def __init__(
        self,
        config: AppConfig,
        runtime: TurnRuntime,
        *,
        overlay_path: Path | None = None,
        overlay: dict[str, Any] | None = None,
        voice: VoicePipeline | None = None,
        tools: ToolRunner | None = None,
        memory: MemoryStore | None = None,
        dream: DreamScheduler | None = None,
        jobs: JobScheduler | None = None,
        queue: QueueEngine | None = None,
        documents: DocumentsScheduler | None = None,
        skills: SkillsService | None = None,
        shell: ShellService | None = None,
        browser: BrowserSession | None = None,
        provider: ProviderHandle | None = None,
        clock: AppClock | None = None,
        delegation: DelegationService | None = None,
    ) -> None:
        self._config = config
        self._startup = config.model_copy(deep=True)
        self._runtime = runtime
        # The handle the runtime and the server were given, so a patch to the engine can point
        # them at a different provider without either of them being rebuilt. ``None`` is the
        # normal case in tests and in the CLI, where there is no panel to change the engine from;
        # a settings service handed one can swap the engine, one handed nothing keeps the
        # provider the process started with and says so in the log if asked to change it.
        self._provider = provider
        #: The engine configuration the current provider was built from. Kept so ``_apply_live``
        #: can tell "the patch changed the connection" from "the patch changed something else"
        #: and not build a second client on every unrelated patch — the applier is idempotent, and
        #: idempotent is not the same as free. Seeded from the configuration the handle was
        #: handed, because that is the configuration its provider was built from — without this,
        #: the first ``_apply_live`` of every launch would build a second identical client and
        #: retire the one already in use.
        self._provider_key: tuple[Any, ...] | None = (
            _engine_key(config.llm) if provider is not None else None
        )
        # Optional because a build with no audio surface at all is a normal build, not a
        # broken one: the settings service does not decide whether voice exists, the probe
        # does, and it is handed the result.
        self._voice = voice
        # Same reasoning for tools: a build with no tool servers is a normal build, and the
        # only live settings it has are the size of a result and how long to wait for an
        # answer — never whether a call is allowed.
        self._tools = tools
        # And for memory: the store is opened by the entry point, and this only decides how
        # much of it reaches a prompt. A settings service handed no store is a settings
        # service with nothing to recall, which is the same as memory being off.
        self._memory = memory
        # And for dream: the scheduler exists only when ``[dream].enabled`` was true at launch,
        # so ``None`` is the normal case rather than a broken one. Handed one, the service can
        # retune its limits and its clock; it cannot arm or disarm it — see RESTART_FIELDS.
        self._dream = dream
        # And for the job clock (ADR-045): handed one, the service can retune its gate, its
        # catch-up rule and its two limits. It cannot arm it or disarm it — ``[jobs].enabled`` is
        # RESTART_FIELDS, and the clock is armed at launch by the entry point.
        self._jobs = jobs
        # And for the conversation queue (ADR-202): handed one, the service can move its seat
        # ceiling — the only live row the queue has. It cannot create rows, cancel jobs or
        # approve anything on a worker's behalf; ``queue.*`` commands are the person's door to
        # those, and the engine's seat arithmetic reads this section, not a remembered number.
        self._queue = queue
        # And for the night clock (ADR-165): the same posture a third time. Handed one, the
        # service can move its hour, its idle gate and its catch-up rule; ``documents.enabled``
        # is RESTART_FIELDS, and a patch reaching the clock through any other door would arm an
        # unattended walk of the person's folders mid-session — the one thing this split exists
        # to make impossible.
        self._documents = documents
        # And for skills (ADR-047): the service is handed whenever the skill files could be read,
        # whatever ``[skills].enabled`` says — the panel manages the files either way. Handed one,
        # the service can retune the context budget and the cost of reading a conversation. It
        # cannot arm or disarm injection: that hook is installed when the runtime is built, and
        # ``skills.enabled``/``skills.dir`` are RESTART_FIELDS.
        self._skills = skills
        # And for the shell (ADR-034): the service exists only when ``[shell].enabled`` was true
        # at launch. Handed one, the service can flip whether the next command gets a window and
        # retune its two bounds; it cannot decide that a command may run, where it runs, or which
        # executable it is — those three are RESTART_FIELDS, and this object cannot reach them.
        self._shell = shell
        # And for the browser (ADR-035): the same switch, on the other half of the machine. This
        # consumer only records what is wanted and repaints the control — relaunching a tool
        # server is an async job owned by ``mcp/lifecycle.py``, not something a synchronous
        # settings applier can do. When the two disagree the surface says so, which is the whole
        # reason this object exists separately from the shell's.
        self._browser = browser
        # The object the two schedulers and the job store read "now" from, when this process has a
        # clock at all. Optional for the same reason the dream and job schedulers are: a CLI run has
        # no panel and no clock, and a settings service handed nothing leaves `[clock]` describing
        # the machine. Handed one, it *mutates that object* rather than keeping a copy — the
        # consumers hold the same reference, so a patch reaches them without a setter on each one.
        self._clock = clock
        # The worker's live trio (A4, 2026-11-12 audit). The three bounds in LIVE_FIELDS are
        # enforced by this object per call; handed nothing, a patch to them validates, logs,
        # writes to the overlay and changes nothing - the silent failure `_build_settings`'s
        # docstring in __main__ describes, arriving in the one section nobody had wired.
        self._delegation = delegation
        self._overlay_path = overlay_path
        # ``overlay`` is for the launch path (ADR-051): the entry point reads the file *before* it
        # builds a provider, a store or a tool list, folds what it accepts into the configuration
        # every one of them is built from, and hands the same accepted patch here so provenance
        # still says "the user set this" rather than "this is the default". Seeding it is not
        # re-reading it — the caller has already applied it to ``config``, and this only records
        # that it was applied.
        self._overlay: dict[str, Any] = dict(overlay or {})
        # Values the person has set that this process cannot use (ADR-051). They live apart from
        # ``_overlay`` on purpose: the overlay is what this process *is running with*, and folding
        # a staged value into it would hand every reader — the panel, ``_source``, the config
        # object — a change that has not happened. They are written to the same file, and read
        # back into this dict at the next launch, which is the whole point of staging them.
        self._pending: dict[str, Any] = {}
        # Every field name this service has itself committed through ``update`` (A5, 2026-11-12
        # audit). It is a history, not a current set: an undone value leaves ``_pending`` but stays
        # here, because the one thing that entitles a write to REMOVE a line from the file is that
        # this service was the one that put it there. Everything the file holds that this set has
        # never named is held across the next write instead of erased by it.
        self._touched: set[str] = set()
        # Set when the person asks for the restart that would apply ``_pending``. The entry point
        # reads it once the server has stopped and exits with the code the shell treats as
        # "relaunch me", which is the only place a restart can be decided: this object asks, the
        # process that owns the process group carries the request out.
        self._restart_requested = False
        self._restart_handler: Callable[[], None] | None = None

        # Provenance is computed by comparing the layers, which is exact and costs two
        # extra config loads at startup — microseconds, and it means the UI never has to
        # guess whether a value is the user's, the launcher's, or ours.
        self._defaults = AppConfig()
        self._file_only = self._file_only_layer(config.paths.config_file)

        # The service adopts the runtime's settings at construction, not only on the first
        # patch. Otherwise a caller that builds a runtime without the config's parameters
        # gets a process answering turns at 2048 tokens while the panel reports 32768 — a
        # disagreement between the two halves of the same sentence, and the kind that only
        # shows up as a wrong number nobody can explain.
        self._apply_live()

    @staticmethod
    def _file_only_layer(config_file: Path | None) -> AppConfig:
        """The file's own layer for provenance — and what to do when the file cannot stand alone.

        ``env={}`` is what makes the layer mean "what the file says", with no launcher variables
        folded in — the comparison every ``_source`` answer depends on. It must not also hide
        the process's *consent* from the loopback guard: ``MAXIMUS_ALLOW_NON_LOOPBACK=1`` is a
        fact about this launch, not a config value, and passing ``{}`` as the guard context used
        to raise ``ConfigError`` out of this second load for a launch the first load had legally
        accepted — a non-loopback ``bind_host`` in ``config.toml`` with the documented opt-in in
        the real environment, the exact pair ``test_config.py`` pins as legal. The service is
        constructed inside ``serve()`` and nothing between here and the handshake catches the
        error, so the shell crash-looped a window that never got a port.

        The residual case is a file whose own *value* is invalid alone and was rescued at launch
        by an env replacement (``allowed_origins = ["*"]`` written in the file, a valid
        ``MAXIMUS_ALLOWED_ORIGINS`` in the environment). There is no file-only answer to that —
        the layer genuinely cannot be validated — and a crash loop is still the wrong sentence
        for a process that started fine. The fallback is the load the launcher itself passed; it
        makes the provenance word approximate for those values, and the log says so out loud.
        """
        if config_file is None:
            return AppConfig()
        try:
            return load_config(config_file, env={}, guard_env=os.environ)
        except ConfigError:
            log.warning(
                "settings: %s does not validate on its own — the launch environment is what "
                "makes it loadable, so provenance will attribute its values approximately",
                config_file,
            )
            return load_config(config_file)

    # ----------------------------------------------------------------------- startup

    def load_overlay(self) -> None:
        """Adopt the persisted overlay, if there is one.

        A settings file that is corrupt, or that names a value this build rejects, is
        reported and skipped: the assistant starts with its startup configuration rather
        than refusing to start. The alternative lets one bad edit — or one downgrade to a
        build with stricter bounds — brick a desktop app.

        The entry point calls this through ``overlay_patch`` at the very top of ``serve()``,
        before anything is built from the configuration, and seeds the service with the result
        (ADR-051). This method is the same read for a caller that built the service first — the
        CLI, and every test here — and it is why the ordering matters: a restart-required value
        read after the tool list is built is a value nothing was built with, which is the fake
        success this module exists to refuse.
        """
        if self._overlay_path is None:
            return
        patch = overlay_patch(self._overlay_path, self._startup)
        if not patch:
            return
        self._merge(patch)
        self._apply_live()
        log.info(
            "settings overlay applied from %s (%d setting(s))",
            self._overlay_path,
            len(_flatten(self._overlay)),
        )

    # ---------------------------------------------------------------------- queries

    @property
    def config(self) -> AppConfig:
        return self._config

    def describe(self) -> tuple[SettingDescription, ...]:
        """Every setting the UI may act on, live and restart-required alike.

        Restart-required settings are included rather than hidden: a panel that cannot show
        them would have to pretend they do not exist, and the user would find out by
        editing config.toml and wondering why nothing changed.

        Such a row is now an *editable* one (ADR-051), and the description carries both halves of
        the disagreement: ``value`` is what this process is running with, ``pending`` is what the
        next launch would use, and the panel that shows one without the other is the reason the row
        used to be greyed out. The refused paths are still shown and still not editable —
        ``patchable`` says so, and ``restart_reason`` carries the sentence explaining why — because
        a control that saves a value nothing can honour is the fake success this module exists to
        prevent.

        The rows arrive **in an order**, and that order is decided here rather than by the page
        (ADR-144). ``described_paths()`` keeps every section alphabetical except ``voice.``,
        where the recognition rows travel together: sorted() had put the model name a remote
        endpoint is asked for four rows into a thirty-three-row section and the picker for the
        weights on this machine thirty-second, which measured as 28 rows and 1 594 px of a
        real drawer between the two. A page that sorted the rows itself would disagree with a
        backend that started ordering them, so the order is on the wire and pinned by a test.

        The deprecated spellings are **not** listed. They are still honoured — a patch naming
        ``shell.headless`` is translated onto the live path and takes effect, and an old
        ``settings.json`` is still read back — but a panel handed both spellings is handed two
        controls for one switch, and it cannot keep both current: a change report names the
        path the switch has now, so the row for the old name keeps the value the process
        reported before the change. Measured on 2026-10-17: applying ``shell.headless = true``
        did make the browser headless (``browser: the server is now running headless``, 09:12:48)
        while the panel went on showing ``false`` in that row next to a ``session.headed`` row
        reading ``false`` — one switch, two rows, and a contradiction on the screen of the
        person who had just clicked apply. The alias stays a door; it is no longer a control.

        A credential is described without its value. The page is a document, and the webview that
        renders it is a place where a script can read an input field; a key that has to be typed
        into that field is a key that any script there can read. So the row carries two facts
        instead — that it is a secret, and whether one is set — which is enough to render the
        control and not enough to take the key anywhere the person did not put it. The value is
        still read back from ``settings.json`` at launch, and still written there, unchanged.
        """
        described: list[SettingDescription] = []
        for path in described_paths():
            value = _get(self._config, path)
            secret = path in SECRET_FIELDS
            pending = path in self._pending
            pending_value = self._pending.get(path)
            described.append(
                SettingDescription(
                    path=path,
                    # A secret never travels. An optional path that is unset travels as the empty
                    # string rather than as nothing: ``build_event`` drops a None field from the
                    # frame, and the panel reads a row with no ``value`` as "not reported" — the
                    # sentence for a backend that said nothing about the setting, when this one said
                    # "not set". The same empty box comes back the other way through
                    # ``_empties_to_none``, which is what makes the round trip close.
                    value="" if secret or (value is None and accepts_none(path)) else value,
                    source=self._source(path),
                    live=path in LIVE_FIELDS,
                    options=options_for(path),
                    # What each accepted option would cost *here*, and whether the value this row
                    # holds is one this machine can act on. Both are facts about the disk and the
                    # build, which is why neither is something the page may work out for itself.
                    option_notes=option_notes_for(path, self._config),
                    secret=secret,
                    has_value=bool(value),
                    # Three facts the panel cannot derive from ``live``. ``patchable`` is the one
                    # that decides whether the row is a control at all: a refused path is shown
                    # with its reason and no way to change it, because the honest alternative is a
                    # box that saves a value nothing reads. ``restart_reason`` says which sentence
                    # to print — "restart to apply" for a staged path, "set this in config.toml"
                    # for a refused one. ``pending`` is the value the next launch would use, and it
                    # is reported apart from ``value`` because the two disagree right now, which is
                    # exactly the state the user needs to see.
                    patchable=path not in REFUSED_FIELDS,
                    restart_reason=REFUSED_FIELDS.get(path) or RESTART_FIELDS.get(path),
                    # What the setting is for, from the one table that answers that question. The
                    # panel's info bubble and the help site's settings page both read this field,
                    # so there is one sentence per setting and not two that can drift apart.
                    help=HELP.get(path),
                    warning=warning_for(path, self._config, value, pending_value, pending),
                    pending="" if pending and secret else (pending_value if pending else None),
                    has_pending=pending,
                    # Two facts about a placeholder, both decided by the process that resolves it:
                    # what is actually in force, and what a patch would have to carry to get back to
                    # the built-in. The page holds neither, and a panel that showed ``value`` alone
                    # was showing an empty box and calling it the standing instruction.
                    effective=None if secret else effective_for(path, value),
                    restore=None if secret else restore_for(path, value),
                )
            )
        return tuple(described)

    def _source(self, path: str) -> SettingSource:
        if path in _flatten(self._overlay):
            return "settings"
        current = _get(self._config, path)
        if current != _get(self._startup, path):
            return "settings"  # changed this session and not yet flushed to disk
        if current != _get(self._file_only, path):
            return "env"
        if current != _get(self._defaults, path):
            return "config"
        return "default"

    # ----------------------------------------------------------------------- changes

    def update(self, patch: dict[str, Any]) -> ChangeReport:
        """Validate a patch, commit it, persist it, apply what this process can apply.

        Raises ``SettingsError`` — with every offending field named — before anything at all
        changes.

        A patch naming a restart-required path is **staged** rather than refused (ADR-051). It goes
        through the same validation a live value goes through, it is written to the same file, and
        it is deliberately kept out of this process's configuration: the next launch reads it before
        it builds anything, and that is the moment "needs a restart" stops being a refusal and
        becomes a plan. ``REFUSED_FIELDS`` are still refused by name, before validation — see the
        comment on that table for why a restart cannot be allowed to reach them.
        """
        flat = _resolve_aliases(_flatten(patch), origin="a settings patch")
        if not flat:
            raise SettingsError("the patch named no settings")

        unknown = sorted(
            p
            for p in flat
            if p not in LIVE_FIELDS and p not in RESTART_FIELDS and p not in REFUSED_FIELDS
        )
        if unknown:
            raise SettingsError(
                "not a setting this build knows: " + ", ".join(unknown), tuple(unknown)
            )

        refused = sorted(p for p in flat if p in REFUSED_FIELDS)
        if refused:
            details = "; ".join(f"{p} — {REFUSED_FIELDS[p]}" for p in refused)
            raise SettingsError(
                f"these settings are not set from the panel, so nothing was changed: {details}",
                tuple(refused),
            )

        # A list setting handed as text becomes a list here, before anything is validated. The panel
        # is the client that hit it — a row that is neither a switch nor a picker is a box of text,
        # and the box sent ``["maximus"]`` to a ``tuple[str, ...]`` — but the fix cannot live only
        # on the page, because the wire is public: a hand-written patch, a script, or the next
        # client would meet the same refusal. A patch that already sends a list is untouched.
        flat = _empties_to_none(_lists_from_text(flat))

        merged = self._config.model_dump(mode="json")
        for path, value in flat.items():
            _set(merged, path, value)

        try:
            candidate = AppConfig.model_validate(merged)
        except ValidationError as exc:
            detail = "; ".join(
                f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
                for error in exc.errors()
            )
            bad = tuple(
                ".".join(str(part) for part in error["loc"])
                for error in exc.errors()
                if error["loc"]
            )
            raise SettingsError(f"invalid value — {detail}", bad) from exc

        # A pydantic-valid engine name is not yet an engine this process can talk to: ``custom``
        # has no default endpoint, so a patch that names it without an address is well-formed and
        # useless. Checked against the candidate before anything is committed, because the rule
        # this module exists for is that a field which cannot take effect is refused by name
        # rather than stored, echoed back as saved, and then ignored.
        if ENGINE_FIELDS & set(flat):
            try:
                check_engine(candidate.llm)
            except EngineConfigError as exc:
                # The intersection is the patch's own engine fields, and it cannot be empty here:
                # this block only runs under the `ENGINE_FIELDS & set(flat)` guard above. The
                # `or ("llm.base_url",)` fallback that used to sit on this line was an assertion
                # that could not fail.
                named = tuple(sorted(ENGINE_FIELDS & set(flat)))
                raise SettingsError(str(exc), named) from exc

        # And the retrieval address (ADR-160), in the same shape and for the same reason: a
        # pydantic-valid section is not yet an address a request can be made against, because the
        # box keeps collecting whole URLs and ports-pelled-onto-hosts, and either would be
        # stored, echoed back as saved, and then fail every lookup at a hostname containing
        # slashes. ``check_rag`` parses; it does not connect — a stopped container must never be
        # the reason the panel cannot fix the address that talks to it. Reachability is the
        # startup line (``rag_availability``), and ADR-162's panel, not this gate.
        if RAG_FIELDS & set(flat):
            try:
                check_rag(candidate.rag)
            except RagConfigError as exc:
                named = tuple(sorted(RAG_FIELDS & set(flat)))
                raise SettingsError(str(exc), named) from exc

        live = {p: value for p, value in flat.items() if p in LIVE_FIELDS}
        staged = {p: value for p, value in flat.items() if p in RESTART_FIELDS}

        # Staging a value this process is already running with is not a change, and it is not
        # something to restart for: the next launch would use the value this launch is using. So it
        # is not reported, and any pending entry for that path is dropped — which is also how a
        # staged change is undone. Put the row back to what is running and the restart offer goes
        # away by itself, with no "discard" control to explain.
        for path in [p for p, value in staged.items() if _same(value, _get(self._config, p))]:
            staged.pop(path)
            self._pending.pop(path, None)

        self._pending.update(staged)
        # Booked here, at the commit point and not before the validation above: a patch that
        # ``SettingsError``-ed owns nothing (the "a refused patch writes no file at all" law), and
        # a patch that committed owns exactly its field names for as long as this process lives —
        # which is what :meth:`_write_overlay` uses to tell its own lines from the file's (A5).
        self._touched.update(flat)
        # Only the live half reaches the running configuration. ``candidate`` — which was validated
        # with the staged values in it, so a cross-field rule sees the combination the user is
        # asking for — is deliberately not adopted; ``_merge`` rebuilds from what this process is
        # actually running with.
        self._merge(flat_to_nested(live))
        persisted = self._write_overlay()
        # A patch that staged everything and changed nothing live is not handed to the consumers.
        # ``_apply_live`` is idempotent, but idempotent is not free and not silent: the voice
        # pipeline rebuilds its VAD on an apply, and a scheduler that records every block it is
        # handed would show a change that did not happen. The staged half reaches them at the next
        # launch, which is the only place it can.
        if live:
            self._apply_live()
            log.info(
                "settings changed: %s%s",
                ", ".join(_named(p, live[p]) for p in sorted(live)),
                "" if persisted else " (not persisted — live for this run only)",
            )
        if staged:
            log.info(
                "settings staged for the next launch: %s — restart the app to apply them",
                ", ".join(_named(p, staged[p]) for p in sorted(staged)),
            )
        return ChangeReport(
            changed={path: live[path] for path in sorted(live)},
            persisted=persisted,
            staged={path: staged[path] for path in sorted(staged)},
            # Everything still waiting, not just this patch's share — including the empty dict,
            # which is the answer that tells a second window its row is no longer staged.
            pending={path: self._pending[path] for path in sorted(self._pending)},
        )

    def _merge(self, patch: dict[str, Any]) -> None:
        """Fold a patch into the overlay and apply it through the same validation path.

        The running configuration is rebuilt from the *startup* config plus the overlay, never from
        whatever ``self._config`` happened to hold. That is what keeps a staged value out of it, and
        what keeps a session of patches from drifting away from the file they were written to.
        """
        self._overlay = _deep_merge(self._overlay, patch)
        self._config = fold_overlay(self._startup, self._overlay)

    def _write_overlay(self) -> bool:
        """Write the overlay, with anything staged on top of it. False means not durable.

        One file holds both halves (ADR-051), because the next launch has to see the staged half —
        that is the entire point of staging. They stay apart in memory because this process is not
        running with the staged half, and every reader in here has to be able to tell the two apart.

        The write merges over the file it is replacing, and the only lines it may drop are ones
        this service itself wrote and has since withdrawn (A5, 2026-11-12 audit). Before the fix,
        ``_overlay`` was the whole truth of the file: one stale value that made the load path skip
        the file wholesale — a law this module has always had, and keeps — left that memory empty,
        and the next panel change replaced a person's whole settings file with that empty memory.
        A skip at read time must not arrive as an erase at write time: what the file holds that
        this service never named is held, and what this service named and withdrew is removed (the
        undo of a staged row still clears the row). And before the bytes are replaced, the previous
        file is kept as ``settings.json.bak`` — the one copy deep — because the file this build
        cannot read is exactly the one whose contents a person may still want back.
        """
        if self._overlay_path is None:
            return False
        try:
            self._overlay_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._overlay_path.with_suffix(".json.tmp")
            # ``_pending`` is keyed by dotted path and the file is nested, so it is folded through
            # ``flat_to_nested`` rather than merged as-is. A file holding ``"voice.enabled": true``
            # next to ``{"voice": {...}}`` would still read back — ``_flatten`` walks dicts, and a
            # dotted key is not a dict — but it would be a file no person editing it could trust.
            staged = flat_to_nested(self._pending)
            merged = _deep_merge(self._overlay, staged)
            # A staged mapping replaces the stored one **whole**, which ``_deep_merge`` does not
            # do to a mapping: it recurses, and an empty staged ``mcp.classify`` merged into an
            # overlay that already holds one would write the old tool lines straight back. The
            # pending value is the merged verdict of ``mcp/server/app.py`` — every line the next
            # launch should have, and no others — so it wins the key outright.
            for path, value in self._pending.items():
                if path in DICT_VALUE_FIELDS:
                    _set(merged, path, value)
            # The file's own lines go *under* everything above: this service wins every field it
            # owns, and holds every field it does not. Read fresh off the disk at write time, not
            # from a startup snapshot, so a hand edit made while the app was down is still there
            # to be kept.
            merged = _deep_merge(self._held_file_lines(self._overlay_path), merged)
            tmp.write_text(
                json.dumps(merged, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            self._keep_previous_file(self._overlay_path)
            os.replace(tmp, self._overlay_path)  # atomic on Windows and POSIX
        except OSError as exc:
            log.warning(
                "could not write %s: %s — the change stays in memory", self._overlay_path, exc
            )
            return False
        return True

    def _held_file_lines(self, path: Path) -> dict[str, Any]:
        """The current file's lines that this service never named, back as a nested patch.

        Read at write time, unvalidated on purpose: the point is not what this build would honour
        — the load path already decided that, and its skip is the law this keeps honest — the point
        is which lines the person's file holds that this service has no history of. Those survive;
        a field named in ``_touched`` does not, because a field this service committed and then
        withdrew (the undo of a staged row is the case) is a row this service is entitled to clear,
        and the value it now owns already sits in the patch being merged on top.

        Unreadable or unparseable holds nothing — an earlier power cut or a half-typed brace cannot
        be merged from — and the bytes of that file are what :meth:`_keep_previous_file` exists for.
        """
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        held: dict[str, Any] = {}
        for leaf, value in _flatten(raw).items():
            parts = leaf.split(".")
            prefixes = {".".join(parts[:i]) for i in range(1, len(parts) + 1)}
            if prefixes & self._touched:
                continue
            held[leaf] = value
        # The keys here are dotted paths, not nesting, so they go through ``flat_to_nested`` —
        # the same folding ``_write_overlay`` gives ``_pending`` two lines above, for the same
        # reason: a file with one key per dotted path is a file nobody editing it could trust.
        return flat_to_nested(held)

    def _keep_previous_file(self, path: Path) -> None:
        """Copy the file being replaced to ``settings.json.bak`` — one copy deep.

        The merge keeps what parses; the backup keeps what does not. The person's one route back
        from a file this build cannot read (or from a value they hand-edited into it while the app
        was down, which this service owns and will overwrite) is the previous bytes, and this call
        is the last moment they exist. A failure here is not swallowed: it lands on
        ``_write_overlay``'s existing "the change stays in memory" path, because a disk that
        refuses a copy is not a disk to claim durability against. No backup exists until the first
        write, and a failed write leaves both the file and its previous backup untouched —
        ``os.replace`` runs only after this returns.
        """
        try:
            previous = path.read_bytes()
        except FileNotFoundError:
            return
        path.with_name(f"{path.name}.bak").write_bytes(previous)

    # ----------------------------------------------------------------------- restart

    def pending_restart(self) -> dict[str, Any]:
        """The staged values, flat and in path order.

        Empty means a restart would change nothing — which is why ``request_restart`` refuses on
        it. A button that restarts the app for no reason is worse than one that does nothing, and a
        restart the shell performs for a patch that staged nothing is a restart loop waiting for
        someone to click it twice.
        """
        return dict(sorted(self._pending.items()))

    def set_restart_handler(self, handler: Callable[[], None] | None) -> None:
        """Hand the service the one thing it cannot work out for itself: how to stop politely.

        The entry point owns the server, so only it can ask the server to shut down. The settings
        service can ask for a restart and must not decide how one happens. ``None`` — the CLI, a
        test, a build with no shell to relaunch it — means there is no way to restart from here, and
        ``request_restart`` then records the request without acting on it rather than pretending.
        """
        self._restart_handler = handler

    def request_restart(self) -> tuple[str, ...]:
        """Ask this process to exit so the shell relaunches it with the staged values.

        Returns the paths that were waiting. Raises if nothing is waiting — see
        ``pending_restart``.

        This is a request, and the word is deliberate. The service sets a flag the entry point reads
        once the server has stopped, and the entry point exits with the code the shell reads as
        "relaunch me" rather than "it crashed" — the difference between a restart and a crash loop
        is who decided, and the shell has to be able to tell. The graceful shutdown itself belongs
        to the handler, so the socket closes, the store checkpoints and the window gets its last
        frame instead of a dead connection.
        """
        if not self._pending:
            raise SettingsError(
                "nothing is waiting for a restart — change a setting that needs one first"
            )
        paths = tuple(sorted(self._pending))
        self._restart_requested = True
        if self._restart_handler is None:
            log.info(
                "restart requested for: %s — nothing here can restart the app, so the next launch "
                "will use them",
                ", ".join(paths),
            )
            return paths
        log.info("restart requested for: %s", ", ".join(paths))
        self._restart_handler()
        return paths

    @property
    def restart_requested(self) -> bool:
        """Whether the person asked for the restart, and the process has not exited yet."""
        return self._restart_requested

    def _apply_live(self) -> None:
        """Hand the current configuration to every consumer that can take a new one.

        Idempotent, so it is simpler and safer than tracking which applier each field needs.
        """
        self._apply_provider()
        # The clock goes first, and it is adopted by mutation rather than handed over: the dream and
        # job clocks below re-arm against whatever `now` means, and a re-arm that read the old zone
        # would publish the answer the person just changed. `apply` says whether the answer actually
        # moved, so writing the same zone back does not re-arm a clock waiting on an hour it already
        # named.
        clock_moved = (
            self._clock.apply(self._config.clock.timezone, self._config.clock.daylight_saving)
            if self._clock is not None
            else False
        )
        if clock_moved and self._clock is not None:
            log.info("the app's clock is now %s", self._clock.describe())
        self._runtime.apply_generation_params(generation_params(self._config.llm))
        self._runtime.apply_health_interval(self._config.server.health_interval_s)
        self._runtime.apply_perf_interval(self._config.server.perf_interval_s)
        self._runtime.apply_system_prompt(self._config.system_prompt)
        # The other consumer of ``[session].headed``. One switch decides whether the browser server
        # gets ``--headless`` and whether the model is told to prefer the tools it can see, so a
        # window that opened and a model that chose as if nobody were watching cannot both be true.
        self._runtime.apply_visibility(self._config.session.headed)
        if self._voice is not None:
            self._voice.apply_config(self._config.voice)
        self._runtime.apply_recall(recall_for(self._config.memory, self._memory))
        if self._dream is not None:
            if clock_moved and self._clock is not None:
                # The hour it is waiting for was worked out in the zone that just stopped being
                # this process's zone, so it is worked out again before the block is adopted.
                self._dream.apply_clock(self._clock)
            self._dream.apply_config(self._config.dream)
        if self._jobs is not None:
            if clock_moved and self._clock is not None:
                self._jobs.apply_clock(self._clock)
            # Publishes its own ``jobs.state``, which is how the panel learns what the clock will do
            # next rather than guessing from the patch it sent.
            self._jobs.apply_config(self._config.jobs)
        if self._queue is not None:
            # No clock to re-arm: the queue has no times in it (ADR-202). The ceiling repaints
            # its own ``queue.state``, which is how the panel's number becomes the engine's
            # number in the same round trip as the patch, in either window.
            self._queue.apply_config(self._config.jobs)
        if self._documents is not None:
            if clock_moved and self._clock is not None:
                self._documents.apply_clock(self._clock)
            # This clock publishes no frame of its own (ADR-165): ``apply_config`` repaints the
            # Documents panel through the service, which is the one painter of ``documents.state``.
            # That repaint is how "next re-index at 02:00" answers with the new time the moment the
            # hour box applies, rather than up to one poll later.
            self._documents.apply_config(self._config.documents)
        if self._skills is not None:
            # And the same for the skills panel: the context budget decides how many activated
            # skills fit, so a patch to it changes the ``injected``/``omitted`` counts the surface
            # carries, and a panel holding the old ones would report a budget this process is not
            # using.
            self._skills.apply_config(self._config.skills)
        if self._shell is not None:
            # Publishes its own ``shell.status`` when the switch or a bound moved, which is how
            # the chip learns what the next command will be rather than guessing from the patch
            # it sent.
            self._shell.apply_config(self._config.shell)
        if self._delegation is not None:
            # The trio from LIVE_FIELDS, and only the trio: the method takes the whole section
            # but adopts three numbers, because everything else about a worker - that it exists,
            # which row starts it, where, with whose inference - is restart-required by ADR-028
            # and stays with the launch that resolved it.
            self._delegation.apply_limits(self._config.delegation)
        if self._browser is not None:
            # Publishes ``browser.status`` when the switch moved, including the case where the
            # running server has not followed it — which is the honest half of a live patch to a
            # capability whose launch flags are fixed.
            self._browser.apply_config(self._config)
        if self._tools is not None:
            self._tools.apply_limits(
                approval_timeout_s=self._config.permissions.approval_timeout_s,
                max_result_chars=self._config.mcp.max_result_chars,
                max_rounds=self._config.mcp.max_rounds,
                # The same-call guard patches with the round ceiling (ADR-200): per turn, live.
                repeat_limit=self._config.mcp.repeat_limit,
                # A live patience, not a live permission: it changes how long a desktop call
                # waits for the machine to go quiet, never which calls are allowed (ADR-067).
                desktop_wait_s=self._config.mcp.desktop_wait_s,
                # A live volume, likewise (ADR-153): which cue an asked card plays, or none.
                approval_sound=self._config.permissions.approval_sound,
                approval_sound_file=self._config.permissions.approval_sound_file,
            )
        logging.getLogger().setLevel(self._config.logging.level)

    def _apply_provider(self) -> None:
        """Point the handle at a provider built from the current engine settings.

        The handle is what makes a live engine change possible at all: the runtime, the tool
        layer, the dream pipeline and the server were each handed that one object at startup, so
        swapping what it forwards to reaches all four without rebuilding any of them. The turn
        already streaming keeps the provider it started on — the runtime hands the old client back
        once that turn ends (``agent.runtime._release_retired_provider``), which is the same bound
        every other live field in this module states, now applied to the engine itself.

        Refusing to build is not fatal here: ``update`` checks the engine before it commits a
        patch, so this path only sees an unbuildable engine when a hand-edited ``settings.json``
        named one. The process then keeps the engine it was started on and says which one and why,
        rather than starting with no inference at all.
        """
        if self._provider is None:
            return
        llm = self._config.llm
        key = _engine_key(llm)
        if key == self._provider_key:
            return
        try:
            provider = build_provider(llm)
        except EngineConfigError as exc:
            log.error(
                "cannot switch to the %s engine: %s — staying on %s",
                llm.engine,
                exc,
                self._provider.engine_name,
            )
            self._provider_key = key  # one attempt per broken configuration, not one per patch
            return
        self._provider_key = key
        self._provider.adopt(provider)


def flat_to_nested(flat: dict[str, Any]) -> dict[str, Any]:
    nested: dict[str, Any] = {}
    for path, value in flat.items():
        _set(nested, path, value)
    return nested


def overlay_patch(path: Path, startup: AppConfig) -> dict[str, Any]:
    """What a persisted ``settings.json`` carries that this build can honour, as a patch.

    Reading it is a separate step from applying it (ADR-051) because of when it has to happen: the
    entry point needs the accepted values *before* it builds the provider, the store, the tool list
    or the voice pipeline, so that a value the panel staged for the next launch is the value all of
    those are built with. A service that reads the file after its consumers exist can only adopt
    the live half, and the restart-required half sits in the file forever, shown back to the user as
    saved and used by nothing.

    A file that is missing is not an event; a file that is corrupt, or that names a value this
    build rejects, is logged and treated as empty. The whole overlay is dropped in that case rather
    than half-applied, because a half-applied one is a configuration nobody can reason about — and
    the alternative to dropping it is refusing to start the app at all.
    """
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("expected a JSON object")
        accepted = _adoptable(raw, str(path))
        # Validated here, against the configuration the launch would otherwise use, so a value that
        # no longer fits is named by its field before anything adopts it. ``_merge`` validates again
        # on the way in; that redundancy is cheaper than a caller that could adopt an invalid value.
        fold_overlay(startup, accepted)
    except (OSError, ValueError, ValidationError, SettingsError) as exc:
        # A validation error is rendered by hand, not with the exception itself: pydantic's
        # rendering of a ValidationError quotes the INPUT (`input_value=…`), and when the refused
        # value is a credential that writes the secret into the log — the one law every other
        # seam of this module protects (ADR-203). This is the patch path's sentence (update(),
        # "invalid value — …"), loc and msg only, for the same reason.
        detail = (
            "; ".join(
                f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
                for error in exc.errors()
            )
            if isinstance(exc, ValidationError)
            else str(exc)
        )
        log.error(
            "ignoring %s (%s: %s) — starting with the startup configuration instead",
            path,
            type(exc).__name__,
            detail,
        )
        return {}
    return accepted


def fold_overlay(config: AppConfig, patch: dict[str, Any]) -> AppConfig:
    """The configuration a launch would run with, given an accepted overlay.

    The overlay goes through the same ``AppConfig`` validation a patch from the panel goes through,
    so a value that no longer fits this build is refused the same way — and named by the same field
    — whether it arrived from a page or from a file edited by hand.
    """
    base = config.model_dump(mode="json")
    for path, value in _empties_to_none(_lists_from_text(_flatten(patch))).items():
        _set(base, path, value)
    return AppConfig.model_validate(base)


def _adoptable(patch: dict[str, Any], origin: str) -> dict[str, Any]:
    """The paths from a disk-sourced patch that a launch can honour, back in patch shape.

    A ``settings.json`` is user-editable text, so it is filtered rather than trusted. Two kinds of
    entry are dropped, each named in the log rather than dropped in silence:

    ``REFUSED_FIELDS`` — the network surface of this process, and the two values a launch cannot
    honour from the file that holds them. They are dropped whether they were written by the panel
    (which refuses them outright) or by hand, and the warning says where they are actually set.

    unknown paths — one key left over from a newer build must not cost the user every setting they
    actually changed.

    Everything in ``RESTART_FIELDS`` **is** adopted, and that is the whole point of staging.
    ADR-019's rule was that a *running* process cannot adopt these paths; it was never a rule that a
    *launch* could not start with them. The entry point reads this file before it builds anything,
    so a staged value is the value the socket, the tool table and the launch flags are all built
    with — which is what makes "needs a restart" a plan instead of a refusal.
    """
    flat = _resolve_aliases(_flatten(patch), origin=origin)
    refused = sorted(p for p in flat if p in REFUSED_FIELDS)
    if refused:
        log.warning(
            "ignoring %s in %s (%s) — those are set in config.toml, not in the overlay",
            ", ".join(refused),
            origin,
            "; ".join(f"{p} — {REFUSED_FIELDS[p]}" for p in refused),
        )
    unknown = sorted(
        p
        for p in flat
        if p not in LIVE_FIELDS and p not in RESTART_FIELDS and p not in REFUSED_FIELDS
    )
    if unknown:
        log.warning("ignoring unrecognised settings in %s: %s", origin, ", ".join(unknown))
    return flat_to_nested(
        {p: value for p, value in flat.items() if p in LIVE_FIELDS or p in RESTART_FIELDS}
    )


def _deep_merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _get(config: AppConfig, path: str) -> Any:
    node: Any = config
    for part in path.split("."):
        node = getattr(node, part, None)
        if node is None:
            return None
    return node


def _set(data: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    node = data
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value
