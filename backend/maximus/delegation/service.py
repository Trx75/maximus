"""Resolve ``[delegation]`` into a worker this build may start, or into the reasons it may not.

The order of :meth:`DelegationService.prepare` is the threat model, in the order ADR-028 sets
it out: the capability has to be switched on in a file, the worker has to be a *pinned*
definition like any other server, the directory has to exist and be writable before anything
is spawned into it, and the worker must not be pointed at the inference slot this process is
using. Each refusal is a problem line rather than an exception, because a process that starts
with a broken delegation row still has to answer turns and say what it refused.
"""

from __future__ import annotations

import logging
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ..config import ENGINE_ENDPOINTS, AppConfig, DelegationConfig
from ..events import DelegationStatus
from ..mcp.discovery import ServerSpec
from ..mcp.own import OwnServer

log = logging.getLogger("maximus.delegation")

#: The environment names by which a worker would be told where its inference lives.
#:
#: Exact names, not a substring search: a worker whose configuration happens to *mention* an
#: address in some other variable is not the same thing as one configured to ask that address,
#: and a check that guessed would refuse honest setups while passing dishonest ones. These are
#: the spellings the three SDK ecosystems use for a base URL, which is the only lever that
#: moves where a completion request goes.
_INFERENCE_ENV = (
    "OPENAI_BASE_URL",
    "OPENAI_API_BASE",
    "OPENAI_API_BASE_URL",
    "ANTHROPIC_BASE_URL",
    "OLLAMA_BASE_URL",
)


def _normalise_endpoint(value: str) -> str:
    """An endpoint as it compares: no trailing slash, lower-cased host part."""
    return value.strip().rstrip("/").lower()


def _writable(directory: Path) -> str | None:
    """``None`` if a file can be created in `directory`, and the reason it cannot otherwise.

    Asked, never assumed — the same move ``scripts/doctor.ps1`` makes for the data directory.
    A ``Path.is_dir()`` check would pass a directory that exists and refuses writes, and the
    worker would then be started into it and fail somewhere inside its own task, where nobody
    reading Maximus's log can see why.
    """
    if not directory.exists():
        return f"{directory} does not exist"
    if not directory.is_dir():
        return f"{directory} is not a directory"
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".maximus-probe-", suffix=".tmp", dir=directory, delete=True
        ) as handle:
            handle.write(b"")
            handle.flush()
    except OSError as exc:
        return f"{directory} is not writable ({exc.strerror or exc})"
    return None


@dataclass(frozen=True)
class DelegationPlan:
    """What ``[delegation]`` resolved to, and everything it refused.

    ``spec`` is ``None`` whenever the worker must not run. The problems travel with it because
    a refusal nobody reads is a refusal that looks like a missing feature: the same strings go
    to the log, to ``session.hello`` and to the tool-server panel.
    """

    spec: ServerSpec | None = None
    problems: tuple[str, ...] = ()
    #: The resolved directory, even when the plan is a refusal — so the panel can show what was
    #: asked for beside the sentence explaining why it was not started.
    working_directory: str = ""


class DelegationService:
    """The config, the plan, and the three bounds a running process reads per call."""

    def __init__(
        self,
        config: DelegationConfig,
        *,
        engine_endpoint: str = "",
        engine_name: str = "",
    ) -> None:
        self._config = config
        #: The three per-call bounds, kept apart from the startup snapshot above (A4,
        #: 2026-11-12 audit): the settings layer can hand these over live, while everything
        #: that decides whether a worker exists at all stays with the launch that read it.
        #: Both names point at one object until the first live patch splits them.
        self._limits = config
        self._engine_endpoint = _normalise_endpoint(engine_endpoint)
        self._engine_name = engine_name
        self._plan = DelegationPlan()
        #: Whether this machine has anything a worker could run in: the definition exists, is
        #: switched on, and its directory resolves and takes writes. Kept apart from ``armed``
        #: because the inference rule can refuse a worker on a machine that could run one, and
        #: those are two different sentences to show a person (see :meth:`status`).
        self._available = False
        # One slot, not a dict. The runtime holds exactly one turn at a time — a request that
        # arrives mid-turn stops the running one before the new one starts (ADR-043) — so a
        # per-turn counter keyed by turn id would be a map that only ever grows.
        self._turn_id = ""
        self._turn_count = 0

    # ------------------------------------------------------------------------- startup

    def prepare(self, definitions: Sequence[OwnServer]) -> DelegationPlan:
        """Resolve the section against the tool-server definitions. Never raises.

        ``definitions`` is the whole of ``<data dir>/mcp_servers.json`` rather than the entry
        this section names, because the other half of the answer is *absent*: a person who
        sets ``[delegation].enabled`` without writing the row has to be told the row is what is
        missing, and that needs the list of what is there.
        """
        self._available = False
        if not self._config.enabled:
            self._plan = DelegationPlan()
            return self._plan

        problems: list[str] = []
        entry = self._config.entry.strip()
        if not entry:
            self._plan = DelegationPlan(
                problems=("[delegation].entry names no tool-server definition, so no worker "
                          "was started",)
            )
            return self._plan

        chosen = next((row for row in definitions if row.name == entry), None)
        if chosen is None:
            known = ", ".join(sorted(row.name for row in definitions)) or "none"
            self._plan = DelegationPlan(
                problems=(
                    f"[delegation].entry names {entry!r}, which is not a tool server this build "
                    f"knows about. The definitions file holds: {known}. A worker is an ordinary "
                    "row — write it there, with a pinned version, before delegation can run.",
                )
            )
            return self._plan

        if not chosen.enabled:
            self._plan = DelegationPlan(
                problems=(
                    f"[delegation].entry names {entry!r}, and that row is switched off in the "
                    "tool-server definitions, so no worker was started. The row's own switch "
                    "decides whether that program may run at all; [delegation] only decides "
                    "whether it runs as a worker — with a directory, the kernel guard, and its "
                    "tools held as code execution.",
                )
            )
            return self._plan

        # The directory, resolved before the spawn rather than checked against a command string.
        raw = self._config.working_directory.strip()
        if not raw:
            self._plan = DelegationPlan(
                problems=(
                    f"[delegation].working_directory is empty, so {entry} was not started. "
                    "Name the directory a worker may start in; this build will not choose one "
                    "for it and will not create the one you typed.",
                )
            )
            return self._plan
        directory = Path(raw).expanduser()
        if not directory.is_absolute():
            self._plan = DelegationPlan(
                problems=(
                    f"[delegation].working_directory is {str(directory)!r}, which is not an "
                    "absolute path. A relative one means whatever directory the shell happened "
                    "to start this process in, which is not a directory anyone chose.",
                )
            )
            return self._plan
        directory = directory.resolve()
        blocked = _writable(directory)
        if blocked is not None:
            self._plan = DelegationPlan(
                working_directory=str(directory),
                problems=(
                    f"[delegation].working_directory cannot be used: {blocked}. {entry} was not "
                    "started, and this build did not create the path.",
                ),
            )
            return self._plan

        # Everything this *machine* had to offer is here: a definition, switched on, and a
        # directory that exists and takes writes. What is left are this build's own rules about
        # inference, which can still refuse a worker on a machine that could run one — and the
        # panel says those two things differently.
        self._available = True

        # ADR-028's seventh property: its own inference, or it does not run.
        if self._config.inference == "shared":
            problems.append(
                f"{entry} was not started: [delegation].inference is 'shared', and this "
                "machine's inference server answers one request at a time (ADR-001). A worker "
                "sharing it would hold the assistant's own answer for the whole delegation. "
                "Set it to 'external' and give the worker its own endpoint."
            )
            self._plan = DelegationPlan(working_directory=str(directory), problems=tuple(problems))
            return self._plan
        clash = self._endpoint_clash(chosen)
        if clash is not None:
            problems.append(clash)
            self._plan = DelegationPlan(working_directory=str(directory), problems=tuple(problems))
            return self._plan

        spec = ServerSpec(
            name=chosen.name,
            command=chosen.command,
            args=chosen.args,
            env=dict(chosen.env),
            source="maximus",
            cwd=str(directory),
            # The orphan guard, asked for here and enforced by the kernel in
            # ``mcp/client.py::_protect_child``. A worker is the third time this repository has
            # been bitten by an orphan (ADR-020, ADR-064), and ADR-028's eighth property is that
            # the guard applies.
            kernel_guard=True,
        )
        self._plan = DelegationPlan(spec=spec, working_directory=str(directory))
        log.info(
            "delegation: %s resolved to %s in %s — its tools are classified as code execution "
            "and are not offered unless [mcp].register_tools names them",
            entry,
            chosen.command,
            directory,
        )
        return self._plan

    def _endpoint_clash(self, chosen: OwnServer) -> str | None:
        """Why this worker would share the assistant's inference slot, or ``None``.

        An exact comparison against the endpoint *this* process is asking. It cannot see inside
        a worker's own config file, and it does not pretend to: the sentence says which variable
        matched, and a worker configured some other way to reach the same server is a thing this
        build has no way to know about. That limit is stated here and in SECURITY.md rather
        than left for someone to discover.
        """
        if not self._engine_endpoint:
            return None
        for key in _INFERENCE_ENV:
            value = chosen.env.get(key)
            if value is None:
                continue
            if _normalise_endpoint(value) == self._engine_endpoint:
                return (
                    f"{chosen.name} was not started: its own configuration sets {key} to "
                    f"{value!r}, which is the endpoint this assistant is asking "
                    f"({self._engine_name or 'the configured engine'}). That server answers one "
                    "request at a time (ADR-001), so a worker sharing it would hold your answer "
                    "for the whole delegation. Point the worker at a different engine."
                )
        return None

    # ------------------------------------------------------------------------ runtime

    @property
    def plan(self) -> DelegationPlan:
        """The last resolution. Empty until :meth:`prepare` runs, which is the off state."""
        return self._plan

    @property
    def enabled(self) -> bool:
        """Whether ``[delegation].enabled`` was true when this process read its config.

        The composition root is not meant to hand a disabled service to the factory at all
        — ``__main__.py`` passes ``None`` when the section is off — but the hello frame's
        contract is *absence*, not ``enabled: false``, so the factory checks the word it is
        about to send instead of trusting who built it. Measured in the real window
        2026-10-30: a disabled build painted "Delegation is on in this build's
        configuration" because the call site handed the service over regardless.
        """
        return self._config.enabled

    @property
    def armed(self) -> bool:
        """Whether this process resolved a worker it is allowed to start."""
        return self._plan.spec is not None

    @property
    def server(self) -> str:
        """The server name the worker's tools arrive under, or ``""``."""
        return self._plan.spec.name if self._plan.spec is not None else ""

    @property
    def working_directory(self) -> str:
        return self._plan.working_directory

    @property
    def timeout_s(self) -> float:
        return self._limits.timeout_s

    @property
    def max_output_chars(self) -> int:
        return self._limits.max_output_chars

    @property
    def max_per_turn(self) -> int:
        return self._limits.max_per_turn

    def is_worker(self, server: str) -> bool:
        """Whether this server name is the delegated worker."""
        return bool(server) and server == self.server

    def card_note(self) -> str:
        """The sentence the approval card adds, naming where the worker runs.

        ADR-028's sixth property is that every delegation is a card, and a card that names the
        tool without naming the directory is missing the one fact a person needs before they
        click. This is the directory the spawn was given — not a path the model repeated.
        """
        if not self.armed:
            return ""
        return (
            f"It runs as a separate program in {self._plan.working_directory}, not in this "
            "process, and it is given no session token and no path to your data."
        )

    def over_turn_limit(self, turn_id: str) -> bool:
        """Whether this turn has already spent its delegations. Checked before the card."""
        if self._turn_id != turn_id:
            return False
        return self._turn_count >= self._limits.max_per_turn

    def count_delegation(self, turn_id: str) -> int:
        """Book one delegation against `turn_id` and say what the count is now."""
        if self._turn_id != turn_id:
            self._turn_id = turn_id
            self._turn_count = 0
        self._turn_count += 1
        return self._turn_count

    @property
    def turn_count(self) -> int:
        """Delegations booked against the turn this process is running right now."""
        return self._turn_count

    # --------------------------------------------------------------------------- live

    def apply_limits(self, config: DelegationConfig) -> None:
        """Adopt the three per-call bounds from a settings patch (ADR-028's live trio).

        ``timeout_s``, ``max_output_chars`` and ``max_per_turn`` are read when a delegation is
        about to start, so the next one gets the new number and one already running keeps the
        window it started with — the same honest bound the shell's two limits state. What
        decides whether a worker exists at all — ``enabled``, ``entry``, ``working_directory``,
        ``inference`` — stays on the startup config this service was planned from: those four
        are restart-required, and a patch that could arm or re-point a worker would break the
        one sentence the whole section is built on. (A4, 2026-11-12 audit: the trio was in
        ``LIVE_FIELDS`` and in the panel's words, but nothing ever called through here, so the
        enforcement point kept answering with the launch-time snapshot.)
        """
        self._limits = config

    # ----------------------------------------------------------------------- reporting

    def status(self, *, connected: bool, problems: Sequence[str] = ()) -> DelegationStatus:
        """What this process will tell a window about the capability.

        Only sent when the section is on. A window that receives no ``delegation`` field is
        told "this build has no worker layer", which is a different sentence from "a worker
        layer that refused to start" — the second one arrives here with ``armed: false`` and
        the reason in ``problems``, in the same shape as ``shell.status`` (ADR-034).
        """
        extra = tuple(self._plan.problems) + tuple(problems)
        return DelegationStatus(
            available=self._available,
            armed=self._plan.spec is not None,
            enabled=self._config.enabled,
            entry=self._config.entry,
            cwd=self._plan.working_directory,
            connected=connected,
            timeout_s=self._limits.timeout_s,
            max_output_chars=self._limits.max_output_chars,
            max_per_turn=self._limits.max_per_turn,
            inference=self._config.inference,
            problems=extra,
        )

    def surface_problems(self) -> tuple[str, ...]:
        """The startup refusals, for the tool-server panel's problem list."""
        return self._plan.problems


def engine_endpoint_for(config: AppConfig) -> tuple[str, str]:
    """The endpoint this process actually asks, and the engine that uses it.

    Resolved the same way the LLM layer resolves it — an empty ``llm.base_url`` means "the
    address this engine uses by default" — so the clash check compares the worker's declared
    target against the real one rather than against a string that might have been overridden by
    an environment variable or a launch flag.
    """
    configured = config.llm.base_url.strip()
    return configured or ENGINE_ENDPOINTS.get(config.llm.engine, ""), config.llm.engine
