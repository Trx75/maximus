"""The wire contract between the UI and the backend.

One versioned envelope in both directions. Every turn ends in exactly one terminal
event (``turn.completed``, ``turn.cancelled`` or ``turn.failed``), and no payload carries
model reasoning unless that window asked for it — ``thinking.show`` opens the one channel
that may, and it is enforced here, at the boundary, rather than trusted to the UI.
Reasoning still never reaches a log record, a stored row, or the replay buffer (ADR-004
as amended by ADR-087).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from .mcp.discovery import URL_MAX_LENGTH
from .mcp.limits import MAX_CONCURRENT_MAX, MIN_GAP_MS_MAX
from .permissions.approvals import Decision as ApprovalDecision
from .permissions.approvals import Grant
from .permissions.policy import Effect as ToolEffect

PROTOCOL_VERSION = 1

Phase = Literal["queued", "thinking", "writing", "executing"]
HealthState = Literal["connected", "queued", "degraded", "offline"]
FinishReason = Literal["stop", "length", "tool_calls", "cancelled", "error"]
#: The groups of numbers an instrument panel can hold, spelled the same as
#: ``llm.types.MetricGroup``. Declared twice on purpose, exactly as ``FinishReason`` and ``Role``
#: are: this file is the wire contract and ``llm/types.py`` is the provider vocabulary, and the
#: runtime copies one into the other field by field. A panel that received a provider object would
#: be able to ask the provider anything.
MetricGroup = Literal["rates", "context", "gpu", "host", "history"]
Role = Literal["user", "assistant"]
MessageState = Literal["complete", "cancelled", "failed"]


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Payload(BaseModel):
    """Base for every outbound payload: closed, immutable, no stray fields."""

    model_config = ConfigDict(extra="forbid", frozen=True)


#: What produced a setting's value. The launcher owns the environment, so a value set
#: there is not a choice the user made, and the UI must not present it as one.
SettingSource = Literal["default", "config", "env", "settings"]


class SettingDescription(Payload):
    """One setting as the process sees it: the value, who set it, and whether it is live.

    Provenance is on the wire because a value the launcher set through an environment
    variable is not a choice the user made, and a settings panel that shows both the same
    way teaches the user that their edit "did not stick" when it is being overridden.

    ``options`` is on the wire for the same reason the live/restart split is: the page should
    render the schema's answer rather than inventing its own list of engines, and a picker built
    from a list written into the page is a picker that can offer a value the backend refuses.

    ``secret`` and ``has_value`` travel together, and the reason they exist is that ``value`` does
    not. A credential is never sent to the page — the page is a document a script can read, and
    the key is what gets a person's account — so the row is told two facts about it instead: that
    it is a secret, and whether one is set at all. Without the second, a panel cannot tell "no key
    configured" from "a key configured and withheld", and those need different sentences.

    ``pending`` and ``has_pending`` are the same pair applied to a staged value (ADR-051). A
    restart-required setting is editable now, and the row has to hold two values that disagree —
    what this process is running with, and what the next launch would use — because a panel that
    shows only one of them is how a person ends up believing their change was ignored, or worse,
    that it applied when it did not. ``None`` means nothing is staged; an empty string on a secret
    row means something is staged and withheld, exactly as ``value``/``has_value`` do.

    ``patchable`` is False for the handful of paths no settings patch may name at all — the network
    surface of this process, and two values a launch cannot honour from the file that holds them.
    Those rows are still described, because a hidden setting is a setting the person will find in
    ``config.toml`` and wonder about; they are not controls, because a box that saves a value
    nothing reads is a lie with a spinner on it. ``restart_reason`` carries the sentence either way:
    why a staged row is waiting, or where a refused one is actually set.

    ``option_notes`` is one sentence per option, and it exists because a list of accepted values is
    not the same information as a list of values that would *work here*. The Whisper sizes are the
    case: all five are accepted, two have weights on this machine, and a picker that showed the bare
    names would offer a 1.5 GB download as though it were a setting. The notes come from the process
    that looked at the disk, so the page never calls a size available because it read a name.

    ``warning`` is the same argument about the row's own value: a sentence the backend produced
    because the value this row holds — the staged one, when something is staged — is one this
    machine cannot act on yet. It is not a refusal; the value is saved and will be used, and the
    sentence says what has to happen first. Absent means nothing is wrong with the value as it
    stands.

    ``help`` is what the setting is for and what changing it costs, written once in
    ``settings_help.HELP`` and sent with the row so the panel's info bubble and the settings page
    of the help site are the same sentence rather than two that can drift. It describes the
    setting; ``restart_reason`` says why a change waits, and ``warning`` says what is missing on
    this machine — three different questions, three fields. Absent means this build has nothing to
    say about that path, which is a gap in the table and not a setting with nothing to explain.

    ``effective`` and ``restore`` are for the one kind of setting whose stored value is a
    placeholder for something else. ``system_prompt`` is that setting: an empty prompt means "use
    the built-in wording", and the resolution lives in the runtime, so a panel showing ``value``
    was showing an empty box and calling it the standing instruction — the person had to write the
    whole prompt from memory to change one word of it, and had no way back to the shipped wording.

    ``effective`` is what this process actually uses, sent when it is not the stored value. It is
    deliberately *not* folded into ``value``: an empty prompt is the state "no override", and
    putting the built-in text in ``value`` would make ``source`` claim a person set what the build
    ships, and would report a patch that changed nothing.

    ``restore`` is the patch value that puts the row back on what this build ships with, and it is
    sent **only when the row is not on it now** — so a control that would do nothing cannot be
    drawn, and the page never has to know that clearing the prompt is how the built-in comes back.
    Both are computed by the process that resolves the placeholder: the page holds no copy of the
    built-in wording and invents no rule about what an empty value means. Neither is ever filled
    for a secret path.
    """

    path: str
    value: Any
    source: SettingSource
    live: bool
    options: tuple[str, ...] = ()
    option_notes: dict[str, str] = Field(default_factory=dict)
    secret: bool = False
    has_value: bool = False
    patchable: bool = True
    restart_reason: str | None = None
    warning: str | None = None
    pending: Any = None
    has_pending: bool = False
    help: str | None = None
    effective: Any = None
    restore: Any = None


VoiceState = Literal["off", "idle", "listening", "recognising", "speaking", "error"]


class VoiceStatus(Payload):
    """The voice surface as this process found it — what exists, and where it is now.

    Part of ``hello`` rather than something the UI has to ask for, because the question "is
    there a microphone at all" is asked before the first frame is drawn. ``available`` holds
    capability strings that came from probing the machine, never from a config file: a build
    with no recogniser reports no ``voice.asr`` and the UI shows no microphone control
    instead of one that does nothing.

    Also published on its own as ``voice.status`` when a live voice setting lands, for the same
    reason ``dream.state`` follows a dream change: the panel that offered the pick has to show
    what the pick did — which voice will read the answer now — rather than what hello said
    before anyone touched it. Replayed, because it is a surface, not a moment.
    """

    available: tuple[str, ...] = ()
    state: VoiceState = "off"
    devices: tuple[str, ...] = ()
    #: Which of ``devices`` gets opened when nobody names one: the microphone the operating
    #: system calls the default, translated into the name ffmpeg can open. ``None`` means the
    #: machine was asked and did not answer, which the UI shows as "no default found" rather
    #: than as whichever device happens to be first in the list.
    default_device: str | None = None
    #: The voices Windows itself has registered, as Windows names them. Not "the voices this build
    #: can speak": a Piper voice is a file in a directory and lives in a different namespace, and
    #: it is reported per engine in ``spoken_languages`` and ``speech_voice`` below, which are what
    #: the panel actually builds a picker from. Kept because it is the answer to "what does this
    #: machine have installed" for the engine that reads that list.
    voices: tuple[str, ...] = ()
    language: str | None = None
    #: Which recogniser this process will use — ``system:MS-1036-80-DESK`` or
    #: ``whisper:base`` — and ``None`` when speech input is off. Sent because the two engines
    #: are not interchangeable in the one number the UI shows most: their confidence scales are
    #: different measurements, and a panel that printed "0.62" without saying which tool
    #: produced it would be comparing figures that do not mean the same thing. Whisper with
    #: language detection on also has no single ``language`` to report, which is why the field
    #: above can be empty while the microphone is perfectly working.
    recognizer: str | None = None
    #: Which engine will make the sound — ``piper``, ``system``, ``openai`` or ``none`` — and
    #: ``None`` when this build has no speech output at all. The counterpart to ``recognizer``
    #: above, and for the same reason: the panel shows a voice name and a rate, and those mean
    #: different things per engine. "alloy" is not a System.Speech voice, "Microsoft Hortense
    #: Desktop" is not an OpenAI one, and "fr_FR-siwis-medium" is a file on disk that neither of
    #: those two will open — so a panel that printed a voice without naming the engine behind it
    #: would be offering a name the engine will refuse. ``openai`` here with an empty address in
    #: the settings is a real state too — the engine was chosen, the endpoint has not been typed
    #: yet — and the panel says so rather than drawing a control that answers nothing.
    speaker: str | None = None
    #: The language the conversation is pinned to — ``fr`` — as the *user* set it, which is a
    #: different field from ``language`` above because that one is what the engine reports about
    #: itself. ``None`` means nobody pinned one: Whisper detects per segment, and System.Speech
    #: hears whatever recognizer Windows has installed.
    speech_language: str | None = None
    #: The languages this machine can speak, as short codes, from the locales its synthesiser
    #: reported for its own voices. A dropdown is built from this and nothing else, so it cannot
    #: offer a language the machine will not pronounce; an empty tuple means the voice host did
    #: not report locales, which is what an older host does.
    spoken_languages: tuple[str, ...] = ()
    #: Which voice will read an answer in ``speech_language``. ``None`` means the machine's
    #: default voice, either because nobody pinned a language or because nothing installed
    #: speaks it — and the second case is in ``problems``/the log rather than hidden.
    speech_voice: str | None = None
    # ------------------------------------------------------------------ the wake word (ADR-048)
    #: Whether this process waits for a name before speech becomes a request. It travels because
    #: ``state`` cannot say it: an open microphone that is waiting for a name and an open
    #: microphone that is taking requests are both ``idle``, and they are two different sentences
    #: to the person standing in front of the machine.
    wake_enabled: bool = False
    #: The phrases, spelled the way the person spelled them, so the tooltip can say what to *say*
    #: instead of leaving them to guess. Empty when ``wake_enabled`` is false.
    wake_words: tuple[str, ...] = ()
    sleep_words: tuple[str, ...] = ()
    #: Whether the wake word has been heard and the stop phrase has not. Only meaningful while
    #: ``wake_enabled``; false on every other build, which is why it is a plain bool here and not
    #: a three-valued field — the three-valued question is answered by ``wake_enabled`` above.
    armed: bool = False
    #: How long silence puts the microphone back to standby, from the process that enforces it.
    #: ``None`` when there is no wake word to time out of.
    wake_timeout_s: float | None = None
    #: Why something is missing, in the tool's own words where they exist.
    problems: tuple[str, ...] = ()


class VoiceStateUpdated(Payload):
    """A change of state, published as it happens.

    ``detail`` carries the reason when the state is ``error`` — the code and ffmpeg's or the
    host's own words — because "voice failed" is not something a user can act on, and a
    missing device is worth naming.
    """

    state: VoiceState
    device: str | None = None
    language: str | None = None
    detail: str | None = None


class VoiceWake(Payload):
    """The microphone was armed, or put back to standby, and why (ADR-048).

    A moment rather than a state, so it is not replayed: a window that connects late learns the
    current answer from ``VoiceStatus.armed`` and learns that it *changed* from the next one of
    these. That split is the same one ``voice.state`` keeps from its own silence.

    ``reason`` is the sentence the log and the chip both show, and it is written here rather than
    derived in the UI because the UI cannot know which of the three causes it is looking at: a
    phrase heard, a phrase heard in the wrong place, or nobody talking.
    """

    armed: bool
    reason: str
    #: The configured phrase that answered. Absent when the change was the timeout.
    phrase: str | None = None
    #: What the recogniser actually said. This is the field that explains a wake word that did not
    #: wake: "maximum" printed next to a configured "maximus" is a fixable sentence, and "nothing"
    #: printed next to a live microphone is a different one.
    heard: str | None = None
    #: The rest of the utterance, when the name came in front of a request ("maximus allume la
    #: lumière") and that request is being run now. Absent when the utterance was only the name.
    command: str | None = None


class VoiceTranscript(Payload):
    """What the recogniser heard, with the recogniser's own confidence attached.

    Confidence travels because the measured numbers are not reassuring - 0.54 to 0.69 for
    synthesised speech replayed through this machine's recogniser — and a UI that rendered a
    transcript as certain would be claiming more than the tool had.
    """

    text: str
    confidence: float | None = None
    language: str | None = None
    latency_ms: int | None = None
    truncated: bool = False
    #: The engine that produced this transcript, when the pipeline knows it. Same reason as
    #: ``VoiceStatus.recognizer`` and stated per utterance as well as per session: a machine can
    #: change engine between two sentences without anyone changing a setting.
    engine: str | None = None


class McpServerStatus(Payload):
    """One MCP server as this process found it — including "it never started", with the reason.

    The shape mirrors ``VoiceStatus`` on purpose: what the machine was probed to have, and
    why a thing the user can see in their own configuration produced no tools.
    """

    name: str
    connected: bool
    version: str | None = None
    protocol: str | None = None
    tools: int = 0
    problem: str | None = None


class ToolOnOffer(Payload):
    """One tool the model is actually offered, and the tier it sits at.

    The effect travels with the name because the honest answer to "what can this assistant
    do to my machine" is a list of what each item does, not a count. ``confirm_first`` is
    there so the panel can say "this one asks first" — the file-upload case, where the
    effect is reversible and the payload still leaves the machine.
    """

    name: str
    effect: ToolEffect
    confirm_first: bool = False


class ToolSurface(Payload):
    """What the model may call, and what was refused before it could.

    ``tools`` lists the tools the model is actually offered, so the UI can say "three tools
    available" from fact rather than from a capability flag. ``problems`` carries every
    refusal — an unclassified tool, a floating version, a command that is not on this
    machine — because a tool that quietly disappeared is a mystery, and ADR-022's whole
    argument is that these refusals are decisions a user should be able to read.
    """

    servers: tuple[McpServerStatus, ...] = ()
    tools: tuple[ToolOnOffer, ...] = ()
    problems: tuple[str, ...] = ()


class ToolStarted(Payload):
    """A call is about to run. Announced before the side effect, never after.

    ``args_summary`` is a truncated, credential-scrubbed rendering, not the arguments: the
    UI has to show what the assistant is doing without becoming a place where a password
    the user typed into a form gets reprinted.
    """

    tool: str
    server: str
    effect: ToolEffect
    args_summary: str = ""


class ToolImage(Payload):
    """One image a tool returned, as base64 with no ``data:`` prefix (ADR-070).

    The bytes go to the window and nowhere else. The model is told an image was shown — that
    sentence is written where the bytes arrive, in ``mcp/client.py`` — and is not given the pixels,
    so this is a picture for the person, not a picture the engine is answering questions about.

    The ceilings are enforced at the server boundary, so a payload of this type is already inside
    ``MAX_RESULT_IMAGE_BYTES`` per picture and ``MAX_RESULT_IMAGE_TOTAL_BYTES`` per call (4 MiB of
    raw bytes, which base64s to ~5.5 MB and is what the socket's frame ceiling is derived from).
    The ``max_length`` on ``ToolFinished.images`` is deliberately looser than the boundary's count
    of four — headroom, so a caller that forgot the promise fails at validation rather than at the
    socket's frame limit — and the byte ceilings are the ones that decide what actually arrives.
    """

    mime: str = Field(min_length=1, max_length=120)
    data: str = Field(min_length=1, max_length=3_000_000)
    size_bytes: int = Field(ge=0)


class ToolFinished(Payload):
    """How a call ended, including the ones that never ran.

    A refusal is reported here rather than swallowed: "the assistant clicked nothing because
    the policy refused" is a fact the user should see next to the tool name, and it is the
    only way a permission system stays visible after it works.

    ``images`` rides the same event as the outcome on purpose: a picture a tool produced belongs
    to the row for the call that produced it, and one event means one paint — a window cannot show
    a screenshot attached to a call it has not yet seen finish.
    """

    tool: str
    ok: bool
    duration_ms: int
    effect: ToolEffect
    error: str | None = None
    approval: str | None = None
    images: tuple[ToolImage, ...] = Field(default=(), max_length=8)


class ToolParked(Payload):
    """A call that was allowed and is waiting for the desktop to be free.

    ADR-067. The desktop server refuses a call while the person's own hand is on the mouse or
    keyboard, and answering the approval card is a mouse click — so the consent restarts the
    ten-second lockout that then blocks the thing that was just consented to. Rather than fail
    the call and let the model explain that away, the runner waits it out and says so here.

    ``reason`` is the server's own state name (``user``, ``takeover_pending``), not a sentence:
    the UI words it, and a code that matches what the server reports is a fact the user can
    check against the assistant's behaviour. ``wait_seconds`` is what the server says remains,
    and it is published again whenever it *grows* — which is the one thing worth interrupting
    someone to see, because it means they touched something again and the clock restarted.
    """

    tool: str
    server: str
    effect: ToolEffect
    reason: str
    wait_seconds: float
    waited_s: float
    budget_s: float


class ApprovalRequested(Payload):
    """A call waiting for a person, with the deadline attached.

    ``expires_in_s`` travels because a card that silently stops working is a UI lie: the
    user needs to know that clicking "allow" in four minutes will do nothing, and the
    backend needs to have already decided that no answer means no.
    """

    approval_id: str
    tool: str
    server: str
    effect: ToolEffect
    args_summary: str = ""
    reason: str
    expires_in_s: float


class ApprovalDecided(Payload):
    """An approval resolved — by this client, another one, or by its deadline.

    Published so a second window closes its card instead of offering a decision that no
    longer refers to anything. ``allow`` covers both "allow once" and "allow for this
    session": what the session decision *additionally* did is the grant in
    ``approvals.state``, which is broadcast at the same moment.
    """

    approval_id: str
    decision: Literal["allow", "deny", "expired"]
    resolved: bool


class ApprovalGrant(Payload):
    """One tool the user allowed for the rest of the session.

    ``uses`` counts the calls that have run on it. A standing permission whose cost is
    invisible is a standing permission nobody revokes, so the count travels with the name.
    """

    tool: str
    effect: ToolEffect
    uses: int = 0


class ApprovalSurface(Payload):
    """Every session grant this process is holding.

    An empty list is a fact worth showing, and it is different from the field being absent on
    hello, which means this build has no approval layer to hold grants at all. Grants are never
    persisted: a new process answers with an empty surface.
    """

    grants: tuple[ApprovalGrant, ...] = ()

    @classmethod
    def of(cls, grants: Iterable[Grant]) -> ApprovalSurface:
        """The ledger's grants, as the wire sees them.

        One mapping, because three places publish this list — the hello, the answer to a card,
        and the gate when a grant lets a call through — and a hand-written copy at each is how
        the list a window is shown stops being the list the gate is consulting.
        """
        return cls(
            grants=tuple(
                ApprovalGrant(tool=grant.tool, effect=grant.effect, uses=grant.uses)
                for grant in grants
            )
        )


MemoryKind = Literal["preference", "fact", "project", "decision", "lesson"]
MemoryOrigin = Literal["user", "model", "dream"]
MemoryStatus = Literal["active", "contradicted", "superseded", "rejected"]


class MemoryFact(Payload):
    """One derived memory, with its provenance attached.

    ``origin`` and ``status`` are on the wire because the explorer's job is to let the user
    tell "I said this" from "the assistant concluded this", and to see that a memory is
    contradicted rather than quietly replaced. A list of strings would show the same words
    and hide the only two facts that matter about them.
    """

    id: str
    kind: MemoryKind
    value: str
    origin: MemoryOrigin
    status: MemoryStatus
    confidence: float
    created_at: str
    updated_at: str
    subject: str = ""
    predicate: str = ""
    source_message_id: int | None = None
    superseded_by: str | None = None


class MemoryConflict(Payload):
    """Two memories that cannot both be true, and the decision about them if there is one.

    An empty ``resolution`` with no ``resolved_at`` is the state the UI should shout about:
    it means the assistant is holding two incompatible things and has not been told which.
    """

    id: str
    a_id: str
    b_id: str
    detected_at: str
    resolution: str = ""
    resolved_at: str | None = None


class MemorySurface(Payload):
    """What is held, what is in conflict, and how much of it there is.

    One frame rather than a per-change delta: the explorer repaints from fact, the same way
    the transcript does, so a client that connected late or missed a frame still shows the
    truth. ``query`` names the search this list answers, because "here are all your memories"
    and "here are the memories matching *hiking*" must not look identical on screen.
    """

    facts: tuple[MemoryFact, ...] = ()
    conflicts: tuple[MemoryConflict, ...] = ()
    counts: dict[str, int] = Field(default_factory=dict)
    query: str = ""
    truncated: bool = False
    # A build with no memory layer answers a memory command rather than ignoring it, and the
    # reason travels here. Same shape as McpServerStatus.problem: "nothing happened" has to
    # say why.
    problem: str | None = None


# ------------------------------------------------------------------ dream (M6)

#: The pipeline's stages, in the order they run. Named here because the UI draws a progress
#: row per stage and a stage the UI has never heard of renders as nothing.
DreamStage = Literal[
    "sweep", "extract", "summarise", "link", "dedupe", "digest", "commit", "audit", "briefing"
]
DreamJobStatus = Literal["running", "completed", "cancelled", "failed"]
ProposalStatus = Literal["pending", "accepted", "rejected", "duplicate", "conflict"]
#: Which stage wrote a proposal row (ADR-126). Two of the nine can propose anything, so the
#: vocabulary is two names and not all of ``DreamStage``: ``extract`` reads the record and must
#: cite a message in it, ``summarise`` reads the memories already held and cites nothing. The
#: question this answers — *may this row cite nothing?* — used to be asked of ``kind``, which is
#: the model's own word for what it thought it was writing, and a live run answered two
#: preference-shaped statements as ``project`` and passed both citation checks on that word.
ProposalStage = Literal["extract", "summarise"]


class DreamJobSummary(Payload):
    """One dream run as the journal lists it.

    ``stage`` is the last stage that *finished*, not the one that is running: a job that was
    cancelled or crashed is described by how far it got, which is also what a resumed run
    skips. ``tokens_used`` comes from the provider's own usage report rather than from an
    estimate, because a resource limit nobody measured is a guess.
    """

    id: str
    started_at: str
    status: DreamJobStatus
    dry_run: bool
    stage: str = ""
    finished_at: str | None = None
    error: str = ""
    model: str = ""
    tokens_used: int = 0
    calls_used: int = 0
    cancel_reason: str = ""
    requested_by: Literal["scheduler", "user"] = "scheduler"
    #: Why this run happened when ``requested_by`` alone would not say — "the 03:30 run did not
    #: happen while this machine was off; this is it". Empty for an ordinary run.
    note: str = ""
    #: The three numbers a person scanning a run history actually reads: how much was read, how
    #: much it wanted to keep, and how much it was allowed to. They come out of the run's own
    #: report, so a job that stopped before the stage that fills them in reports 0 — and its
    #: ``stage`` is what tells that apart from a run that found nothing.
    episodes: int = 0
    candidates: int = 0
    committed: int = 0


class DreamProposal(Payload):
    """Something dream would like to remember, and what happened to it.

    A proposal is not a memory. It carries the pipeline's *rationale* and the message ids it
    cites so a person can decide without trusting a number, and its ``status`` says whether
    it was accepted, rejected, or parked as a duplicate or a contradiction with the reason
    naming what it collided with.
    """

    id: str
    job_id: str
    kind: MemoryKind
    value: str
    status: ProposalStatus
    created_at: str
    #: Written by the pipeline, never by a client: which stage produced this row. A row may cite
    #: nothing only when this says ``summarise`` (ADR-126).
    stage: ProposalStage = "extract"
    subject: str = ""
    predicate: str = ""
    confidence: float = 0.5
    rationale: str = ""
    evidence: tuple[int, ...] = ()
    note: str = ""
    decided_at: str | None = None
    decided_by: Literal["user", "system"] | None = None
    fact_id: str | None = None


class DreamSurface(Payload):
    """The dream journal as this process holds it: recent runs, open proposals, and the rules.

    A snapshot rather than a delta, exactly like ``memory.state``, and for the same reason: a
    window that connected mid-run has to be able to paint the truth in one frame. The config
    fields travel because "dream mode is off" and "dream mode ran and found nothing" must not
    look the same on screen, and because a schedule the UI invents is a lie about when the
    assistant will be thinking.
    """

    jobs: tuple[DreamJobSummary, ...] = ()
    proposals: tuple[DreamProposal, ...] = ()
    counts: dict[str, int] = Field(default_factory=dict)
    enabled: bool = False
    schedule: str = ""
    idle_only: bool = True
    dry_run: bool = False
    auto_commit: bool = False
    #: Whether a run the clock missed — a machine that was off at 03:30 — is made up at the next
    #: launch. Travels with the surface because the journal is where that rule is read and set.
    catch_up: bool = True
    #: When the scheduler will next run, if it is going to run at all.
    next_run_at: str | None = None
    running_job_id: str | None = None
    truncated: bool = False
    problem: str | None = None


class DreamProgress(Payload):
    """One stage starting, finishing or failing.

    Stage names and counts, never the text the model produced: the pipeline's working notes
    are as private as a turn's reasoning channel, and the report is what a person reads.
    """

    job_id: str
    stage: DreamStage
    status: Literal["started", "finished", "failed", "skipped"]
    detail: str = ""
    items: int = 0
    tokens_used: int = 0


class DreamStageReport(Payload):
    stage: DreamStage
    status: Literal["finished", "failed", "skipped"]
    items: int = 0
    ms: int = 0
    detail: str = ""


class DreamLinkProposal(Payload):
    """A relationship between two existing memories.

    Proposed only. Committing a relation needs the ``links`` table ARCHITECTURE.md §5 defers,
    and a pipeline that wrote edges nobody reviewed would be inventing structure under the
    user's data.
    """

    a_id: str
    b_id: str
    relation: str


class DreamReport(Payload):
    """What one run produced — the dry-run report, the daily summary and the briefing.

    ``stopped`` names why a run ended before its last stage ("cancelled", "token_budget",
    "provider") instead of leaving a partial run to look like a finished one. ``problem``
    carries a stage failure in the model's or the provider's own words where they exist.
    """

    job_id: str
    dry_run: bool
    status: DreamJobStatus
    started_at: str
    stages: tuple[DreamStageReport, ...] = ()
    episodes: int = 0
    candidates: int = 0
    duplicates: int = 0
    #: Candidates this job dropped because an earlier candidate of the same job already said them
    #: (ADR-128). Apart from ``duplicates``: "the store holds it" and "this run said it twice".
    restatements: int = 0
    contradictions: int = 0
    committed: int = 0
    proposals: tuple[DreamProposal, ...] = ()
    links: tuple[DreamLinkProposal, ...] = ()
    summary: str = ""
    open_questions: tuple[str, ...] = ()
    next_actions: tuple[str, ...] = ()
    briefing: str = ""
    tokens_used: int = 0
    calls_used: int = 0
    finished_at: str | None = None
    stopped: str = ""
    problem: str = ""


# ------------------------------------------------------------- scheduled jobs (M9)

#: How often a job repeats, counted from its own start time rather than from a cron
#: expression. Words rather than a cron field because the panel has to answer "when is
#: the next one?" in the same terms the person typed when they set it — and because a cron
#: expression on a desktop machine that is off at the scheduled minute answers a question
#: nobody in front of the screen asked (see ADR-045).
#:
#: ``minute`` and ``hour`` are the two that make the count next to them (``every``) worth
#: having, and they are a different kind of rule from the four calendar ones: a calendar rule
#: is "the same wall-clock time, N units on", while an hourly job is N hours of elapsed time
#: from its anchor. Both are counted from the anchor in local wall-clock terms, which costs
#: something at a DST change — spelled out in ``jobs/recurrence.py`` and measured there.
JobFrequency = Literal["minute", "hour", "day", "week", "month", "year"]

#: The largest count a job may ask for. Generous in every unit — 1 000 minutes is sixteen
#: hours, 1 000 years is past any job anyone has written — and bounded so the arithmetic in
#: ``recurrence.py`` stays arithmetic rather than becoming a date the platform cannot name.
EVERY_MAX = 1_000

#: ``skipped`` is the run that never reached the model: the assistant was busy, or the job
#: was asked for and the runtime refused the slot. It is a status rather than an error string
#: because "it did not run" and "it ran and failed" are different questions, and the second
#: one is the one that has a stack trace behind it.
JobRunStatus = Literal["running", "completed", "cancelled", "failed", "skipped"]


class JobDefinition(Payload):
    """One scheduled job, as the person who wrote it named it.

    ``start_at`` is a *local* wall-clock time with no offset, because it is what someone
    typed into a date control on this machine; the scheduler reads it in the zone this process
    was told the time is — the machine's own while ``[clock].timezone`` is empty (ADR-136) —
    and reports ``next_run_at`` in UTC like every other timestamp on this wire. The two
    spellings are deliberate and the panel labels both, which is the one place a zone change
    is visible on a job row: the wall time does not move, the instant does.

    ``recurring_prompt`` is optional in the way the brief asks for: empty means the base
    prompt is used every time, including the first. When it is set, the base prompt runs
    once and this one runs on every occurrence after that. The ``prompt`` on each run row is
    what says which one a given run actually sent, rather than leaving a reader to re-derive
    it from the run count.
    """

    id: str
    name: str
    base_prompt: str
    frequency: JobFrequency
    start_at: str
    created_at: str
    updated_at: str
    recurring_prompt: str = ""
    enabled: bool = True
    #: How many of ``frequency`` sit between two occurrences: ``15`` + ``minute`` is a quarter
    #: hour, ``2`` + ``week`` is a fortnight. One count for every unit rather than a field that
    #: is meaningful for two of them and has to be remembered to ignore for the other four, and
    #: ``1`` is exactly what every job written before this field existed meant.
    every: int = Field(default=1, ge=1, le=EVERY_MAX)
    #: When this job will next run, in UTC, or ``None`` when it is switched off or its start
    #: time is still in the future in a way the scheduler will not fire early for.
    next_run_at: str | None = None
    #: Every occurrence this job has a row for, skipped ones included. The panel counts this for
    #: "N runs so far" and on the delete sentence, because a skipped occurrence is part of the
    #: job's history — it is the row that says the 09:00 pass did not happen. It is *not* the
    #: number that answers "which prompt does the next run send"; that is ``sent_runs``, and
    #: keeping the two apart is the whole reason both are on the wire.
    runs_so_far: int = 0
    #: The occurrences that reached the prompt — every row except the ``skipped`` ones. This is
    #: the index the scheduler calls ``Job.prompt_for`` with, so it is the only number from which
    #: the panel can say "next run sends the base prompt" and mean it: a job whose first
    #: occurrence hit a busy assistant has one row and no sent run, and its next run is still the
    #: base one. Named here rather than derived in the window because the window is given a
    #: truncated run list, and a count it computes from that list is a count of the page.
    sent_runs: int = 0


class JobRun(Payload):
    """One occurrence of one job: when it ran, what it sent, what came back, what broke.

    This is the record the brief asks to be able to track — *when* it ran and *whether an
    error occurred* — so the fields that answer those two questions are not optional.
    ``output`` is the answer the model gave, capped by ``[jobs].max_output_chars`` with the
    cap stated in ``truncated``; ``error`` is the failure in the backend's own words.
    """

    id: str
    job_id: str
    job_name: str
    started_at: str
    status: JobRunStatus
    requested_by: Literal["scheduler", "user"]
    prompt: str = ""
    finished_at: str | None = None
    output: str = ""
    error: str = ""
    #: The scheduled occurrence this run belongs to, as a local wall-clock string. Empty for
    #: a run someone asked for by hand, and set for a catch-up run — which is how "did the
    #: 09:00 job run this morning" is answered from the row rather than from a guess.
    scheduled_for: str = ""
    turn_id: str | None = None
    model: str = ""
    #: Why this run happened the way it did, when ``status`` alone would not say: "catch-up
    #: for the 2026-10-16 09:00 occurrence this machine slept through", "your message took
    #: the slot". Prose, on purpose, next to the machine-readable status.
    note: str = ""
    truncated: bool = False


class JobSurface(Payload):
    """The jobs this process holds, the runs it has recorded, and the rules it runs under.

    A snapshot rather than a delta, exactly like ``memory.state`` and ``dream.state``: every
    job command is answered with a fresh one, so two windows and a late reconnect cannot
    drift into disagreeing about what is scheduled. The config fields travel because "the
    clock is off in config.toml", "no jobs are defined" and "a job is running right now" are
    three different sentences on screen.
    """

    jobs: tuple[JobDefinition, ...] = ()
    runs: tuple[JobRun, ...] = ()
    counts: dict[str, int] = Field(default_factory=dict)
    #: Whether this build armed the clock at launch (``[jobs].enabled``). A job the user
    #: defined is the authorisation for the run; this is the machine-wide switch that can
    #: still hold every one of them back.
    enabled: bool = False
    #: Whether a job waits for the assistant to be idle before it starts. Travels because the
    #: panel has to say which rule a run that has not started is waiting on.
    idle_only: bool = True
    #: Whether an occurrence that passed while this machine was off or asleep is made up at
    #: the next chance, rather than silently lost.
    catch_up: bool = True
    running_run_id: str | None = None
    truncated: bool = False
    problem: str | None = None


class QueueRow(Payload):
    """One row of the conversation queue (ADR-202): what the person pressed, and what became
    of it. Mirrors ``store/queue.py``'s ``QueueJobRecord`` field for field — the panel's row is
    the store's row, and a wire field invented between the two is a claim the table never made.

    ``conversation_id`` is empty-or-absent until a worker starts and stays absent if the person
    later deletes that conversation from the History panel (the v17 ``SET NULL`` law): the row's
    own sentence stands with its load path gone, and the panel says so rather than offering a
    click that leads nowhere.
    """

    id: str
    prompt: str
    status: Literal["queued", "running", "paused", "done", "failed", "cancelled"]
    conversation_id: str | None = None
    turn_id: str = ""
    created_at: str = ""
    started_at: str = ""
    finished_at: str = ""
    output: str = ""
    error: str = ""
    truncated: bool = False


class QueueSurface(Payload):
    """The queue's rows, the worker ceiling this build runs under, and how many seats are taken.

    A snapshot like every other surface, and the ceiling travels with it for the reason ADR-200
    states for the repeat limit: a row that reads ``paused`` means nothing until the panel can
    name the rule that paused it — and that rule is a number the person can change in the panel
    itself, so the painted ceiling must be the one the engine just applied, not one remembered
    from a frame before someone else's window patched it.
    """

    rows: tuple[QueueRow, ...] = ()
    max_workers: int = 1
    running: int = 0
    #: Rows still owed work — ``queued`` and ``paused`` together. The count is the store's and
    #: not the length of the rows above: that list is cut at ``QUEUE_LIMIT``, and "3 waiting" on
    #: a chip is a claim about the whole queue, not about the page showing it.
    waiting: int = 0
    truncated: bool = False
    #: Why this paint is not the queue. ``None`` is the normal case; the two sentences it can
    #: hold are "this build has no conversation queue" (no store — the hello said so by absence,
    #: and this answers a command that arrived anyway) and the reason the store refused to drop
    #: a row, which is the panel's only route to WHY its remove did nothing.
    problem: str | None = None


class QueueNotice(Payload):
    """One sentence about one queue job, for the popup over the main window (ADR-202).

    The person asked to be told when a job finished **or when it needs them**. The two halves
    ride different frames on purpose, and both are honest about what the backend can know: a job
    that needs a tool approval needs it through ``approval.requested``, which already reaches
    every window (the card IS the popup, and re-announcing it here would be a second claim about
    one wait); and what this frame can honestly say is that a worker ended — finished, failed,
    cancelled, or interrupted by a restart — and the panel is where its report waits. A job that
    needs *an answer* ends its turn saying so in the report; the engine does not parse prose to
    find out, and a notice invented from guessing would be a claim this build cannot make.

    Not a state frame, and published with ``replay=False``: re-popping a job that finished while
    no window was open would alert a person to news the panel already tells them, in a frame
    whose whole job is "look now".
    """

    queue_id: str
    kind: Literal["done", "failed", "cancelled", "interrupted"]
    sentence: str = Field(max_length=300)
    conversation_id: str = ""


#: Where a skill came from. ``manual`` is a prompt someone typed into the panel;
#: ``conversation`` is one the model read out of a conversation and the person confirmed;
#: ``downloaded`` is one this machine fetched from somebody else's repository (ADR-093). The
#: distinction is recorded rather than inferred because the panel shows it, and because a skill
#: the model wrote and one the person wrote deserve different trust in whoever reads the list —
#: and a third kind deserves less than either, which is why it arrives switched off.
SkillSource = Literal["manual", "conversation", "downloaded"]

#: The bounds a skill has to fit inside. The name is a label in a list, so it is short.
#:
#: **The prompt has no bound** (ADR-094). It used to be 8 000, allowed to be "as long as a job's
#: prompt (``JobCreateCommand.base_prompt``) and no longer", on the reasoning that both are text
#: that goes into a turn. That reasoning conflated two
#: different things: what this app is willing to *keep*, and what one turn can *carry*. The first is
#: a file on this machine and costs nothing; the second is bounded, live and configurable, and it
#: is ``[skills].max_context_chars``, enforced where it matters — in ``SkillStore.context_block``,
#: which leaves a skill that does not fit out **whole** and counts it rather than cutting an
#: instruction mid-sentence. A bound on the file turned "somebody published a long skill" into a
#: refusal to install it at all, which is the wrong place to make that decision and the wrong
#: answer to make.
SKILL_NAME_MAX = 80
SKILL_SUMMARY_MAX = 300
#: Provenance bounds (ADR-093). ``origin`` is the repository a downloaded skill was fetched from
#: — the ``owner/repo`` the search listed, which is what a person would type into a browser or
#: hand to the CLI themselves, so it is bounded like a path rather than like prose. ``upstream``
#: is the skill's own name inside that repository, which is what a re-fetch asks for by name.
SKILL_ORIGIN_MAX = 200
SKILL_UPSTREAM_MAX = 120


class SkillDefinition(Payload):
    """One skill, as it stands in its own file under the skills directory.

    ``prompt`` is the thing that gets injected into a turn when ``enabled`` is true — an
    instruction the person wrote or confirmed, not text retrieved from a store, which is why
    the panel lets them read it in full rather than showing a summary of it.

    ``conversation_id`` is provenance, not a foreign key: the conversation a skill was distilled
    from may be long gone, and nothing reads this to decide what the skill may do.
    """

    id: str
    name: str
    prompt: str
    enabled: bool = True
    created_at: str
    updated_at: str
    source: SkillSource = "manual"
    conversation_id: str = ""
    #: What this skill is for, in one line — the model's own sentence when it was distilled,
    # otherwise empty. Shown in the list; nothing in the backend reads it.
    summary: str = ""
    # ------------------------------------------------------------------ provenance (ADR-093)
    #
    # Three fields that are empty for a skill this machine did not fetch, and the whole record
    # for one it did. They are on the definition rather than kept in a side table because the
    # skill file is the record — a person reading ``<data dir>/skills/<id>.json`` by hand should
    # be able to see whose words they are running, and a downloaded skill whose origin was not in
    # its own file would be a skill that quietly becomes "manual" the moment someone copies it.
    #: The repository it was fetched from, in the ``owner/repo`` spelling the search listed.
    origin: str = ""
    #: Its name inside that repository — what an update re-fetches by name. Not the same as
    #: ``name``, which is the display label and which the person may have edited.
    upstream: str = ""
    #: The content hash the fetcher computed for the file it installed. It is what makes "already
    #: up to date" a fact rather than a guess, and it is the fetcher's own spelling, not ours.
    hash: str = ""
    #: How many files the downloaded skill shipped besides its instructions. They are counted and
    #: reported and never read or run by this build; the number is here so the panel can say that
    #: a skill arrived with three scripts in it rather than leaving that for someone to find out.
    extra_files: int = 0


class SkillProposal(Payload):
    """A skill read out of a conversation, **not saved**.

    This frame is the confirmation step: the person sees the name, the one-line reading of what
    the conversation was about, and the prompt the model would write, and only a ``skill.create``
    from them puts it on disk. Nothing in the backend holds a pending proposal — if this window
    closes, the proposal is gone, because it was never a record of anything.

    ``note`` carries what the call actually read and how it went, when the three fields alone
    would not say: how many messages of the conversation were looked at, whether the answer had
    to be repaired because the model wrapped it in prose.
    """

    proposal_id: str
    name: str
    summary: str
    prompt: str
    conversation_id: str
    model: str = ""
    created_at: str
    note: str = ""


class SkillsSurface(Payload):
    """Every skill this process holds, and the rules it injects them under.

    A snapshot rather than a delta, for the reason every other surface here is one (ADR-016):
    two windows and a late reconnect must not disagree about what is in effect. The config
    fields travel because "no skills are defined", "skills are switched off in config.toml" and
    "three are on but only two fit the context budget" are three different sentences on screen,
    and the third one is invisible unless the budget is stated next to the count.
    """

    skills: tuple[SkillDefinition, ...] = ()
    counts: dict[str, int] = Field(default_factory=dict)
    #: Whether this build injects skills into turns at all (``[skills].enabled``, armed at
    #: launch). A skill the person activated is the authorisation for that skill; this is the
    #: machine-wide switch that can still hold all of them back.
    enabled: bool = False
    #: The character budget the injected block is cut to, and how many of the enabled skills
    #: fit inside it. Both travel so "this skill is on but did nothing" is a sentence the panel
    #: can actually say rather than one the user has to guess at.
    max_context_chars: int = 0
    injected: int = 0
    omitted: int = 0
    #: Where the files live, as this process resolved it. The panel prints it, because the
    #: feature's promise is that these are files the person can manage from outside the UI too.
    dir: str = ""
    #: Files this build could not read, each named with the reason. A skill that failed to load
    #: is reported here rather than left out of ``skills``, or the panel would assert "you have
    #: no skills" about a file that is sitting in the directory.
    problems: tuple[str, ...] = ()
    truncated: bool = False
    # ------------------------------------------------------------- downloading (ADR-093)
    #: Whether this build can fetch a skill from another repository at all. Carried on the surface
    #: rather than left for the first search to discover, because "there is no fetcher on this
    #: machine" is a sentence worth printing next to the search box instead of after a click on it.
    can_download: bool = False
    #: What it would run — ``skills@1.7.4 (bundled) at <path>; git found``, or the reason there is
    #: nothing to run. The panel prints it, because a person deciding whether to install a skill
    #: from a stranger is entitled to know which program is doing the fetching.
    fetcher: str = ""


class SkillsRejected(Payload):
    """A skill command, or a distillation attempt, that changed nothing — with the reason."""

    reason: str
    fields: tuple[str, ...] = ()


class SkillSearchResult(Payload):
    """One skill the search found, named the way the index names it (ADR-093).

    ``source`` and ``name`` together are the two things a person has to read before pressing
    install: *whose* repository, and which skill inside it. They are carried in the index's own
    spelling rather than rewritten, because they are also the two arguments a fetch is made of —
    a person who wants to check what this build is about to download can type them.

    ``installs`` is the index's own count, and it travels because it is the only signal the search
    gives about how much of this is a stranger's repository nobody has downloaded and how much is
    something a lot of people are running. It is a number the index chose to publish, not a
    measurement this machine made, and the panel says so in the row.
    """

    name: str
    source: str
    installs: int = 0
    #: The index's own page for this skill, when it named one. Nothing here links to it — this
    #: build opens no browser from a panel — but the address is what a person would check, so it
    #: is printed as text.
    page: str = ""


class SkillsSearch(Payload):
    """What a keyword search came back with, for the one window that asked.

    Not a surface, and not replayed: it is the answer to a question one window asked, and a window
    that connects later did not ask it and should not be shown somebody else's search results as
    though they had. ``note`` carries what the fetch itself said when an empty list would not be
    the honest answer — that the search tool is not on this machine, that it answered without
    exiting cleanly, that nothing matched the words.
    """

    query: str
    results: tuple[SkillSearchResult, ...] = ()
    note: str = ""
    at: str = ""
    truncated: bool = False
    #: The publisher the page was narrowed to, empty for the whole index. Carried because the
    #: frame is what the panel prints these rows against: a page narrowed to one publisher and a
    #: page from the whole index look identical otherwise, and the second is a much longer list.
    owner: str = ""


class ShellStatus(Payload):
    """The shell surface as this process found it — what exists, and whether it is hidden.

    Absent from ``hello`` when ``[shell].enabled`` was false at launch, which is the normal
    case and a different sentence from "enabled and no shell on this machine": the second one
    arrives here with ``available: false`` and a line in ``problems`` saying where it looked
    (ADR-021 — the UI draws what the process reported, never what it hopes).

    Also published on its own as ``shell.status`` when the live fields change or a command
    starts and stops, for the same reason ``voice.status`` follows a language pick: the control
    that flipped head to head has to show what the process is now doing, not what hello said
    before anyone touched it. Replayed, because it is a surface and not a moment.

    ``headless`` is the only field a person can change from the UI, and it is a visibility
    switch: it decides whether the command gets a console window they can watch. What the
    capability *is* — whether the model is offered a shell at all, where a command starts,
    which executable answers — is fixed before the process starts, like every other answer to
    "what may this model do" (ADR-034).
    """

    #: A shell executable was found on this machine at startup. Not "the capability is on":
    #: ``enabled`` is the configuration answer and this one is the machine's.
    available: bool = False
    #: ``[shell].enabled`` as this process started with it. Always true when this frame is
    #: sent at all — a process with the capability off has no shell surface to advertise.
    enabled: bool = False
    headless: bool = True
    #: Which executable answers, as a name rather than a path: the path is the user's own
    #: filesystem layout and nothing on the wire needs it.
    shell: str | None = None
    #: Where a command starts. Sent because the model is never given a directory argument, so
    #: this is the only answer to "where did that command run".
    cwd: str = ""
    timeout_s: float = 60.0
    max_output_chars: int = 8_000
    #: Commands running right now. The chip puts a dot on this number.
    running: int = 0
    problems: tuple[str, ...] = ()


class DelegationStatus(Payload):
    """The delegated-worker surface as this process resolved it (ADR-028).

    Absent from ``hello`` when ``[delegation].enabled`` was false at launch — the normal case,
    and a different sentence from "enabled and refused to start", which arrives here with
    ``armed: false`` and the reason in ``problems``. Same shape as ``shell.status`` for the
    same reason: the UI draws what the process reported, never what it hopes.

    ``cwd`` is on the wire because the model is never given a directory argument, so this is the
    only answer to "where did that worker run" — and because a refusal naming the directory that
    was asked for is actionable in a way "it did not start" is not.

    ``armed`` is not ``enabled``. ``enabled`` is what the file says; ``armed`` is what this
    process could actually resolve — a pinned definition, a directory that exists and takes
    writes, and a worker that is not pointed at the one inference slot. A row that reads
    *enabled* while nothing is armed is the fake success this build refuses everywhere else.
    """

    #: Whether this machine has anything a worker could run in: the definition exists, is switched
    #: on, and its directory resolves and takes writes. Kept apart from ``armed`` because the
    #: inference rule can refuse a worker on a machine that could run one, and "there is nowhere to
    #: put it" and "it is there and this build said no" are different sentences.
    available: bool = False
    #: ``[delegation].enabled`` as this process started with it. Always true when this frame is
    #: sent at all.
    enabled: bool = False
    #: The definition this section names, whether or not it was found.
    entry: str = ""
    #: What this process resolved into a spawn it is allowed to make: ``available``, plus a worker
    #: that is not pointed at the one inference slot this machine has.
    armed: bool = False
    #: The worker's server name as it appears in the tool-server list, once armed.
    connected: bool = False
    cwd: str = ""
    timeout_s: float = 300.0
    max_output_chars: int = 8_000
    max_per_turn: int = 1
    inference: str = "external"
    problems: tuple[str, ...] = ()


class BrowserStatus(Payload):
    """The browser this build can drive, and whether the next window will be visible.

    Absent from ``hello`` when this build has no browser layer at all — which is not the same
    sentence as "a browser layer that found nothing", and that one arrives here with
    ``available: false`` and a line in ``problems`` naming every place it looked (ADR-035).

    Two headedness fields rather than one, on purpose. ``headed`` is what the running server's
    command line says; ``wanted_headed`` is what the person has asked for. A Playwright MCP
    server decides that when it launches the browser, so when the switch moves the honest answer
    is "the running one is still headless and the next one will not be" — which is what
    ``pending_restart`` says in one word. A single field would have to be one of the two and
    would be wrong half the time.
    """

    #: A runtime and a browser were both found at startup. Not "a browser window is open":
    #: the server opens the page on the first tool call that asks for one.
    available: bool = False
    #: Whether this build was asked to use one at all — ``playwright`` named in ``[mcp].servers``.
    #: Kept apart from ``available`` because "this machine has a browser" and "this build will
    #: drive one" are two answers, and the head switch draws itself from the second so it never
    #: offers to show a window the configuration has already ruled out.
    enabled: bool = True
    headed: bool = False
    wanted_headed: bool = False
    pending_restart: bool = False
    #: A short name for what was found — ``chromium-1248``, ``msedge``, ``chrome`` — plus the
    #: path when this build resolved one itself. The version is deliberately not claimed: it
    #: would be a guess read from a directory name rather than from the browser.
    browser: str | None = None
    browser_path: str | None = None
    #: How the browser was chosen: ``configured``, ``playwright-cache`` or ``system``.
    browser_source: str | None = None
    #: The runtime in one line, e.g. ``@playwright/mcp 0.0.83 via node.exe (bundled)``.
    runtime: str | None = None
    #: Whether the profile is kept in memory instead of written to disk.
    isolated: bool = True
    output_dir: str = ""
    problems: tuple[str, ...] = ()


class McpToolRow(Payload):
    """One tool a server advertised, and the state of the person's switch on it (ADR-068).

    Every advertised tool gets a row, including the ones this build refuses to offer. A switch
    drawn next to a tool the classification table refused would otherwise be a control that does
    nothing, with nothing beside it to say why. ``enabled`` is what the person asked for and
    ``offered`` is what this build did; they differ in both directions — a tool switched off is
    not offered, and an unclassified tool is not offered however its switch reads.
    """

    server: str
    #: The name the *server* advertises, not the qualified one the model is offered. The panel
    #: groups rows under its server, and a qualified name cannot be split back up again: server
    #: names may contain underscores.
    tool: str
    effect: ToolEffect
    enabled: bool
    offered: bool
    #: What blocks it: ``off``, ``unclassified``, ``code-execution``, ``invalid schema``,
    #: ``name collision``, ``head mode`` (ADR-092), or empty.
    reason: str = ""


class McpServerDefinition(Payload):
    """One tool server as its owner configured it, with what came of it.

    ``env`` is never on the wire — only the *names* of its keys, because an MCP server's
    environment is exactly where a token for someone else's service tends to live.
    """

    name: str
    command: str = ""
    args: tuple[str, ...] = ()
    #: ``stdio`` or ``streamable-http`` (ADR-133). A remote row shows its ``url`` where a stdio row
    #: shows its command line, and its ``header_keys`` where a stdio row shows ``env_keys``; the
    #: default keeps every row written before that change reading exactly as it did.
    transport: str = "stdio"
    #: The endpoint, for a remote row. Never a secret on its own — a URL is the part of a remote
    #: definition the row has to show — while the header *values* stay off the wire, as ``env``
    #: values always have.
    url: str = ""
    #: ``maximus`` (written in Maximus's own file), ``browser`` (the command line this build
    #: assembled from what it measured on this machine — the only one the head/headless switch
    #: relaunches, ADR-035) or ``claude-user`` / ``claude-project`` (found in someone else's
    #: configuration, which Maximus reads and never writes).
    source: str = "maximus"
    #: Whether this build may start it at all. A discovered server that nobody enabled is
    #: listed with this false rather than left out, so "why is there no browser" has an answer.
    enabled: bool = True
    #: Whether a process is actually connected right now, as the running hub reports it.
    connected: bool = False
    tools: int = 0
    #: The version a package runner was told to fetch, when one was. Empty means the command is
    #: an executable path, which is pinned by being a path.
    package: str = ""
    #: A refusal, in the server's own words: a floating version, an unknown transport, a
    #: command that is not on this machine. Empty means nothing was refused.
    problem: str = ""
    #: Whether this entry came from a file Maximus owns and the user may edit from the UI.
    editable: bool = False
    #: Whether the panel's update control makes sense on this row at all (ADR-088). True for a
    #: definition this build owns whose command asks a runner to fetch a package, and for the
    #: browser row this build assembled itself — the one row with no definition to rewrite, whose
    #: update installs into the package tree its entry point was read out of. False for a row whose
    #: command is an executable path (the path is its pin) and for one found in another tool's
    #: configuration, which is updated in that file and not here. Computed rather than left to the
    #: UI to infer from the name, because "is this row ours" is a fact about this build.
    updatable: bool = False
    env_keys: tuple[str, ...] = ()
    #: The *names* of the request headers a remote row sends, for the same reason ``env_keys``
    #: exists: the value is where a bearer token lives, and a row that reprints it puts a credential
    #: in a window that takes screenshots.
    header_keys: tuple[str, ...] = ()
    note: str = ""
    #: How often this server may be called, as its row says (ADR-091): a cap on calls in flight
    #: and the floor on the spacing between their starts, in milliseconds. Both zero means
    #: unlimited, which is what a row read out of another tool's configuration always says — this
    #: build reads those files and never writes them, so there is nowhere honest to put a number
    #: for a server it does not own.
    max_concurrent: int = 0
    min_gap_ms: int = 0
    #: Whether this row's "Head" switch is on: may this server act while the person is watching
    #: (ADR-092, ADR-110)? Since ADR-110 this is the switch's position on **every** row, and the
    #: name outlives the meaning: for an ordinary row it is read out of the allow-list (absent means
    #: off, the shipped state), and for a row where ``head_exempt`` is true it is the absence of a
    #: refusal (so an untouched watched surface ships **on**). The panel does not have to know which
    #: of the two it is looking at to draw the switch; it passes the flag below with it so the click
    #: can say which list to write.
    head_allowed: bool = False
    #: Whether this row is one of the watched surfaces — the browser window and any server acting
    #: on the desktop. Since ADR-110 that no longer means the chip cannot speak for the row; it
    #: means the row starts allowed, and it is what decides which of the two file keys a click on
    #: the switch writes. The surfaces are still what head mode is *about*, which is why the
    #: default runs the other way for them.
    head_exempt: bool = False


class McpSurface(Payload):
    """Every tool server this build knows about, and the state of the file that holds them.

    Published as ``mcp.servers`` after any change and carried in ``hello``, like every other
    surface: a window that opens late has to show the same list the one that was open during
    the change is showing.
    """

    servers: tuple[McpServerDefinition, ...] = ()
    #: Every advertised tool, per server, with the state of its switch: the one-by-one menu the
    #: panel draws (ADR-068). Empty for a server that never connected — there is nothing to name.
    tools: tuple[McpToolRow, ...] = ()
    #: Problems with the *definitions file* — a corrupt JSON, an entry with no command. Server
    #: startup problems live on ``ToolSurface.problems`` and on each entry's ``problem``.
    problems: tuple[str, ...] = ()
    #: Where the editable definitions live, so the UI can name the file it just wrote.
    path: str = ""
    #: Whether a change took effect in this process or only on disk. ``"live"`` means the
    #: server was started or stopped just now; ``"restart"`` means the definition is saved and
    #: will be used the next time the tool servers start; ``"grant"`` means a permission is saved
    #: and will be used the next time *this process* starts, which is a longer wait than the tool
    #: servers restarting (ADR-108); ``""`` means nothing was just changed and this paint is only
    #: the current state — which is what ``hello`` and ``mcp.list`` carry. Saying which of the four
    #: happened is the difference between a saved setting and a claimed one.
    applied: str = "restart"
    #: Names this build was told to remove from the panel, and so neither assembles nor lists
    #: (ADR-081). They are absent from ``servers``, which is what a removal asks for, and absent
    #: from nothing else: the panel names each one here, with the one control that puts it back.
    dismissed: tuple[str, ...] = ()


class McpRejected(Payload):
    """A tool-server change was refused, with every offending field named."""

    reason: str
    fields: tuple[str, ...] = ()


class McpUpdate(Payload):
    """What one "check for a newer release" click turned out (ADR-088).

    Published with ``replay=False``, like ``mcp.catalog``: it reports one lookup at one moment, not
    a condition this process holds, and a window that connects later should not be shown that
    another window pressed a button twenty minutes ago. The panel repaints either way, so the row
    itself always shows the command line that is now true — this frame is the *why*, and it is the
    only place the version the index named is ever written down.

    ``outcome`` is the whole answer, and the five words are chosen so that a person can act on
    each one:

    * ``updated`` — the pin moved and the server was restarted with it.
    * ``current`` — the pin is already the newest release the index names. This is the common case
      on a machine that has not changed, and saying it is the point of the control: "nothing
      happened" and "there was nothing to do" are different answers.
    * ``unchanged`` — the index named something else (older than the pin, or a shape this build
      will not order against it) and the pin was left where it was.
    * ``refused`` — this row is not something the panel can update: it starts an executable rather
      than fetching a package, its definition belongs to another tool, or the index answered with a
      version the pin rule would not accept.
    * ``unavailable`` — the index did not answer, or this build has no way to install what it named.
    """

    name: str
    #: The package this row runs, as it read before the click: ``windows-mcp==0.8.8``.
    package: str = ""
    #: What the index named as newest, or empty when it did not name one.
    latest: str = ""
    #: ``updated`` | ``current`` | ``unchanged`` | ``refused`` | ``unavailable``.
    outcome: str
    #: The sentence for the row: which version replaced which, or why nothing did.
    detail: str = ""
    #: ``live`` / ``restart`` / ``""`` — the same three words as ``McpSurface.applied``, and the
    #: same reason for saying which: a pin written to a file is not a server that restarted.
    applied: str = ""
    #: Which index answered, so the row can name where the number came from.
    index: str = ""
    took_ms: float = 0.0


class McpCatalogEnv(Payload):
    """One environment variable a registry package asks for — its name, never a value.

    ``default`` is the *publisher's* suggested value and is on the wire for display only. It is
    never written into a definition: an environment value is the one field here that reaches a
    process with power, and a default that arrived over the network from someone else's metadata is
    not this build's choice to make. ``secret`` is the publisher's own claim, which is why it is
    drawn as a mark on the row rather than trusted as one.
    """

    name: str
    required: bool = False
    secret: bool = False
    description: str = ""
    default: str = ""


class McpCatalogHit(Payload):
    """One server the public MCP registry describes, as far as this build is willing to trust it.

    ``server_name``/``command``/``args``/``env``/``note`` are a **draft** for the add form, and
    nothing in this frame writes anything (ADR-082). The person reads the line and presses the same
    ``mcp.add`` control they would have used to type it, which is where the pin rule and the name
    rule already live. A hit is a suggestion with a provenance line, not an install.

    Since ADR-133 a hit can also be a remote endpoint, in which case the draft is ``url`` and the
    form it fills is the other one. The rule that decides which is the registry's own: an entry with
    a ``packages`` entry on a stdio transport is a program this build would start, and an entry with
    only ``remotes`` is an address it would dial.

    ``problem`` is empty when this build would accept that draft and is otherwise the *store's own*
    refusal sentence — the same :meth:`maximus.mcp.own.OwnServer.pin_problem` the panel will get if
    the draft is submitted. Printing it now rather than after the click is the difference between a
    row that says "this line will be refused, here is why" and a form that refuses a person's
    submission with no warning.
    """

    #: The registry's own name, reverse-DNS with one slash: ``io.github.modelcontextprotocol/
    #: server-filesystem``. Shown because it is the only identifier that says who published this.
    registry_name: str
    title: str
    version: str = ""
    description: str = ""
    #: ``active`` or ``deprecated``, as the registry's own metadata says. A deprecated server is not
    #: hidden: 21 of the 300 measured entries were deprecated, and a person searching for an old
    #: tool may well want the old tool.
    status: str = ""
    repository: str = ""
    #: ``npm``, ``pypi``, ``oci`` — the kind of package the registry points at, and the reason an
    #: ``oci`` row has no command line. Since ADR-154 ``mcpb`` is the kind this build can *install*
    #: rather than hand-type: for such a hit, ``bundle_url`` and ``bundle_sha256`` carry what the
    #: registry itself named, and the panel offers an install button instead of a command line.
    registry_type: str = ""
    identifier: str = ""
    #: The downloadable ``.mcpb`` location and its registry-published hash, from an ``mcpb``
    #: package entry (measured 2026-11-07: 73 of them, each carrying ``identifier`` and
    #: ``fileSha256``). Empty for every other kind. The hash is integrity from the search side;
    #: it is not author trust, and the install path says which one it checked.
    bundle_url: str = ""
    bundle_sha256: str = ""
    server_name: str = ""
    command: str = ""
    args: tuple[str, ...] = ()
    #: Which of the panel's two forms the ``use this`` chip fills: ``stdio`` gets the command line,
    #: ``streamable-http`` gets the url (ADR-133).
    transport: str = "stdio"
    #: The endpoint a remote hit advertises, read straight out of the registry's ``remotes`` array.
    #: Empty for a package hit. Whether this build would accept it is ``problem``'s business, and a
    #: cleartext remote url is refused there — the same sentence the store will answer with.
    url: str = ""
    env: tuple[McpCatalogEnv, ...] = ()
    #: What only the person can supply: a required variable, an argument the registry left
    #: unfilled, a runner this build had to guess.
    needs: tuple[str, ...] = ()
    note: str = ""
    problem: str = ""
    #: Whether the name this build derived is already used by a server on this machine. Measured:
    #: the tails of registry names recur across namespaces (``/mcp``, ``/mcp-server``), so two hits
    #: can want the same row name. It is said here rather than resolved by silently renaming one.
    name_taken: bool = False


class McpCatalog(Payload):
    """The answer to one ``mcp.search``: what the registry said, and what this build made of it.

    Published with ``replay=False``, like ``llm.tested``: it answers a click, it is not a condition
    this process holds, and a window that connects later should not be shown a search someone else
    ran. The panel asks again when it wants a fresh answer.

    The four counts exist because one number would be a lie. The registry returns *every version of
    every match* — measured: ``search=filesystem&limit=100`` gave 100 entries for 10 distinct
    servers — and much of what it lists is a server this build cannot start at all. "100 entries, 10
    servers, 4 of them servers this build cannot start, 6 shown" is the sentence a person can act
    on.

    What counts as "cannot start" moved on 2026-11-01 (ADR-133): an entry whose only offering is a
    ``streamable-http`` remote is now something this build can dial, so it is shown and ``dropped``
    falls. What stays in ``dropped`` is an entry with neither a stdio package nor a remote on a
    transport this build speaks — an ``oci`` image, or an ``sse`` endpoint. How far the count fell
    is measured in the ROADMAP row for that change, not asserted here.
    """

    query: str
    hits: tuple[McpCatalogHit, ...] = ()
    #: ``""`` on a real answer — including an answer that matched nothing. Otherwise ``timeout``,
    #: ``unreachable``, ``http``, ``malformed`` or ``unavailable`` (this build has no lookup wired
    #: in at all). "No server matched" and "the registry did not answer" are different things to act
    #: on, and the measured service is slow enough (0.7 s to over 60 s, one request never answered)
    #: that both are ordinary outcomes.
    error: str = ""
    detail: str = ""
    took_ms: float = 0.0
    #: Entries the registry returned; distinct servers among them; servers this build left out
    #: because nothing about them is a stdio process; hits actually sent to the panel; and servers
    #: that survived the filter and were still not sent, because the list stops at
    #: :data:`~maximus.mcp.catalog.MAX_HITS`. The last one is new (ADR-134) because the other four
    #: stopped adding up the day a remote entry became a row: ``github`` answered 27 servers, 0 left
    #: out, 12 shown, and 15 of them were counted nowhere. A page cannot recover that from a
    #: truncated list, so the number travels.
    seen: int = 0
    distinct: int = 0
    dropped: int = 0
    shown: int = 0
    capped: int = 0
    #: How old this answer is. ``0.0`` means the registry was asked just now; anything else means it
    #: came out of the cache, and the panel says so instead of re-measuring a claim.
    age_s: float = 0.0


class SessionHello(Payload):
    backend_version: str
    #: Which process is answering — the answering bus's own ``launch_id``, drawn when that bus was
    #: built, because the thing it identifies is the sequence of ``seq`` numbers on the wire
    #: (ADR-130). ``backend_version`` cannot answer that question — a restart the panel asked for
    #: relaunches the same build — and a page that guesses wrong either keeps a turn that died
    #: with the old process
    #: (a caret streaming forever, a Stop button naming a turn id nobody has) or drops cards the
    #: person still has to answer after a reconnect inside one process. Empty means a backend older
    #: than the field, which the UI answers the way it answered before: by the version.
    #:
    #: A window sends this back as ``resume_launch`` on a reconnect, naming which process drew the
    #: ``resume_from`` it carries. It is the only way the backend can tell a cursor from a dead
    #: process from a position in its own sequence: the digits cannot say it, and a bus that has
    #: counted five frames answers ``replay=0`` to a cursor of five and to a cursor of nine hundred.
    #: A label and not a credential — the socket is admitted by its single-use ticket, and a
    #: reconnect naming an id this process has never heard of is answered honestly, not refused.
    launch_id: str = ""
    protocol: int = PROTOCOL_VERSION
    capabilities: tuple[str, ...] = ()
    model: str | None = None
    max_context: int | None = None
    voice: VoiceStatus | None = None
    tools: ToolSurface | None = None
    # Absent means this build has no memory layer at all; an empty MemorySurface means one
    # exists and holds nothing. The explorer renders those differently.
    memory: MemorySurface | None = None
    # Same distinction for the dream journal: no dream layer at all, versus one that is
    # switched off, versus one that ran and found nothing to propose.
    dream: DreamSurface | None = None
    # The scheduled jobs and their run log, painted on connect like the journal and the
    # explorer. Absent means this build has no job layer at all (the store could not be
    # opened); present with no jobs means the layer exists and nothing has been scheduled yet.
    # A panel that opened blank because it waited for a frame would read as "nothing ran", which
    # is the one thing it must not assert — a run may have happened while this window was shut.
    jobs: JobSurface | None = None
    # The conversation queue (ADR-202): what this person pressed "Send to jobs queue" on, what
    # became of it, and the worker ceiling. Same absent-means-no-layer law as the jobs surface
    # above it — and for the same reason a panel that opened blank waiting for a frame would
    # assert "nothing is queued" about rows it has not read.
    queue: QueueSurface | None = None
    # The skills this build holds, painted on connect like the job list. Absent means this build
    # has no skills layer at all (the directory could not be opened); present with none means it
    # exists and nothing is defined yet. A panel that opened blank because it waited for a frame
    # would read as "you have no skills", which is the claim it must not make about files it has
    # not read.
    skills: SkillsSurface | None = None
    # The document index, painted on connect like the three above. Absent means this build has no
    # documents layer to paint at all — no store, or no ``[rag]`` extra — which is also the state
    # where the StatusBar draws no chip. Present means the layer exists, and its own fields say
    # the rarer sub-states: the switch off, the database unreachable, a walk running right now in
    # another window. (ADR-162)
    documents: DocumentsSurface | None = None
    # Absent when this build was started with ``[shell].enabled = false``: the capability is not
    # in this process, so there is nothing for a control to toggle. Present means there is, and
    # says whether a shell executable was actually found.
    shell: ShellStatus | None = None
    # The delegated worker this build could resolve (ADR-028). Absent means the section was off
    # at launch, which is the shipped default and the whole design; present means someone asked
    # for a worker, and the frame says whether this process could actually start one and why not.
    delegation: DelegationStatus | None = None
    # The browser this build can drive (ADR-035). Absent means there is no browser layer in this
    # process at all; present with ``available: false`` means it looked and found nothing, with
    # the places it looked in ``problems``. The head/headless chip draws from this and from
    # ``shell`` together, because one switch now governs both.
    browser: BrowserStatus | None = None
    # Every tool server this build knows about — the ones it owns, the ones it shipped, and the
    # ones it found in someone else's configuration — so the MCP panel can show what exists and
    # what was refused before anyone asks for it.
    mcp: McpSurface | None = None
    # The session grants this process is holding (ADR-022 as amended 2026-10-16). Part of hello
    # because they are the permissions a fresh window is inheriting: a page that opens late has
    # to be able to see, and revoke, what a card clicked earlier let through. An empty list means
    # none; absent means this build has no approval layer at all.
    approvals: ApprovalSurface | None = None
    # Every setting the UI may act on, live and restart-required alike, so a fresh panel
    # starts from what this process is actually using. Part of hello rather than a request
    # the UI has to remember to make: connection state, exactly like the transcript.
    settings: tuple[SettingDescription, ...] = ()


class SessionGap(Payload):
    """The replay this socket asked for could not cover everything it asked for.

    A reconnect names the cursor it stopped at (``resume_from``), and the bus keeps a bounded
    window of recent frames. When the cursor sits behind the oldest frame still held, the hole
    between them is real and unfillable, and a page that is handed the later frames with no word
    about the earlier ones shows a streamed answer with its middle missing while asserting that
    nothing was lost. This frame is the word: it says where the client stopped, where the buffer
    starts, and how many frames are gone.

    Like ``session.hello``, its ``seq`` is the bus cursor rather than a new event — it is sent to
    one socket, not published — so the page must not treat it as a frame to deduplicate against
    the replay that follows it.
    """

    resume_from: int
    oldest_seq: int
    missing: int


class HealthUpdated(Payload):
    state: HealthState
    model: str | None = None
    busy: bool | None = None
    queued: int | None = None
    phase: str | None = None
    tokens_per_s: float | None = None
    latency_ms: float | None = None
    detail: str | None = None


class LlmTested(Payload):
    """One probe of the inference endpoint, asked for by name from the settings panel (ADR-076).

    The health loop already answers "is the engine up" on a timer, and its frame is what the top
    chip draws. This frame answers the other question — *this* endpoint, with *these* settings I
    just saved, right now — so it names what was probed, which ``health.updated`` never does: a
    chip that says "connected" cannot tell you whether it reached the URL you typed a minute ago
    or the one the process fell back to.

    Not replayed. A reachability reading is a measurement of one moment, and a window that opens
    later showing a stale one would be reporting a connection it never made. The panel keeps the
    answer while it is open and drops it the moment an ``llm.`` setting moves, because the thing
    that was tested is then not the thing that is configured.

    ``detail`` is the server's own words when it had any, or the name of the exception when the
    probe itself failed — the same rule ADR-075 applies to a tool server that never came up.
    """

    engine: str
    base_url: str | None = None
    model: str | None = None
    version: str | None = None
    reachable: bool
    loaded: bool | None = None
    latency_ms: float | None = None
    detail: str | None = None


class RagTested(Payload):
    """One dial of the vector database's address, asked for from the settings panel (ADR-196).

    ``LlmTested``'s shape at the other door the panel can reach, answering the same question of
    a different dependency: not "is the container up on a timer" but "does *this* address, from
    *these* staged settings, answer as Qdrant, right now" — which is why ``address`` is spelled
    back: the panel must show what was dialed, not what it believes is saved.

    ``reachable`` means **"a database answered as Qdrant at that address"**, not "retrieval
    works". A missing collection is a reachable database — the container is fine and the
    indexing walk is what fills it — so it arrives green with ``collection_missing`` set;
    conflating the two would tell a person to fix a running container. ``enabled`` rides along
    because the switch is restart-required and the probe deliberately measures the address, not
    the switch; the panel says which is which rather than the frame implying a third state.

    ``detail`` is the reachability ladder's own sentence, one source: ``rag.qdrant`` already
    writes distinct lines for nothing-listening / not-the-REST-port / collection-missing, and
    this frame carries those words instead of coining shorter near-misses.

    Not replayed, the same law as ``llm.tested``: a reachability reading measures one moment,
    and a window that opens later showing a stale one would report a connection it never made.
    """

    reachable: bool
    collection_missing: bool = False
    enabled: bool = False
    address: str | None = None
    version: str | None = None
    collection: str | None = None
    points: int | None = None
    latency_ms: float | None = None
    detail: str | None = None


class PerfSeries(Payload):
    """One graph's worth of samples, oldest first, exactly as the engine sampled them.

    A ``None`` inside a series is a sample the engine did not take and stays one. Measured on
    Strata 0.1.43 (2026-10-17): the prefill series held 6 nulls in its last 8 samples while the
    engine was idle. Turning those into ``0`` would draw a flat line at zero — a measurement of
    zero prefill throughput — where the truth is that there was nothing running to measure.
    """

    decode_tok_s: tuple[float | None, ...] = ()
    prefill_tok_s: tuple[float | None, ...] = ()
    gpu_util: tuple[float | None, ...] = ()
    vram_used_gib: tuple[float | None, ...] = ()
    gpu_temp_c: tuple[float | None, ...] = ()
    gpu_power_w: tuple[float | None, ...] = ()
    cpu_pct: tuple[float | None, ...] = ()
    disk_read_mb_s: tuple[float | None, ...] = ()
    ram_used_gib: tuple[float | None, ...] = ()
    pcie_rx_mb_s: tuple[float | None, ...] = ()


class PerfStatus(Payload):
    """The inference server's instrument panel, as the server reported it.

    The UI never calls the inference server — ADR-001's split, the page talks only to this
    process — so every number on the performance panel is one this process fetched and put on the
    wire. This frame is also the whole reason the
    panel exists: Maximus does not sample the GPU or the CPU itself. The engine already samples
    both — measured at 1.076 s per sample into a 60-sample ring buffer — and a second sampler
    here would give the screen two disagreeing opinions about the same hardware, with nothing on
    screen saying which one a given card came from.

    Units are in the field names because the engine's own payload does not say: it reports
    ``gpu_mem_used`` as a bare byte count. GiB is what its monitor tab divides by, and GB would
    disagree with that by 7% at 24 GiB.

    Replayed, like every other surface: a window that opens mid-generation should show the
    generation, not an empty panel until the next poll.
    """

    reachable: bool
    #: Why there are no numbers, in the engine's or the transport's own words.
    detail: str | None = None
    latency_ms: float | None = None
    model: str | None = None
    version: str | None = None
    gpu_name: str | None = None
    #: ``generating`` / ``idle`` as the engine spells it — what the other numbers describe.
    engine_state: str | None = None
    phase: str | None = None
    queued: int | None = None
    generated: int | None = None
    max_tokens: int | None = None
    elapsed_s: float | None = None
    decode_tok_s: float | None = None
    prefill_tok_s: float | None = None
    #: The last finished request's rate, from the engine's request log. Separate from
    #: ``decode_tok_s`` so the panel can label it "last run" instead of showing it as now.
    last_decode_tok_s: float | None = None
    gpu_util: float | None = None
    gpu_temp_c: float | None = None
    gpu_power_w: float | None = None
    gpu_power_limit_w: float | None = None
    vram_used_gib: float | None = None
    vram_total_gib: float | None = None
    cpu_pct: float | None = None
    ram_used_gib: float | None = None
    ram_total_gib: float | None = None
    disk_read_mb_s: float | None = None
    disk_write_mb_s: float | None = None
    pcie_rx_mb_s: float | None = None
    context_used: int | None = None
    context_max: int | None = None
    history: PerfSeries = PerfSeries()
    #: Which groups this engine measures at all, so the panel can hide the cards it has no
    #: numbers for instead of drawing a wall of em dashes. ``None`` means the frame does not say
    #: — the shape a build older than this field sends — and the panel then draws everything, as
    #: it always did. An empty tuple is the opposite claim, and the one a cloud engine makes:
    #: nobody at an API is going to tell this application about a GPU it cannot see.
    #:
    #: Measured on 2026-10-18 against the Ollama actually installed here: it answers
    #: ``GET /metrics`` with 404 page not found, so "reachable" and "measures nothing" are both
    #: true of the same working server, and a panel that could only express one of those two
    #: would have to lie about the other.
    capabilities: tuple[MetricGroup, ...] | None = None
    #: Who produced the numbers in this frame. ``"engine"`` is the case ADR-044 was written about:
    #: the engine samples its own machine and this process copies it. ``"maximus"`` means the
    #: figures came from the request this process made — the engine's own token counts over this
    #: process's own clock — and the panel has to say that rather than letting them read like an
    #: instrument panel the engine published.
    measured_by: Literal["engine", "maximus"] = "engine"
    #: Which engine this frame describes, so the panel can name it instead of implying every
    #: engine is Strata.
    provider: str | None = None
    #: The engine's sample period, measured by this process — the engine never states it.
    #: ``None`` until two reads have been compared, which is the UI's cue to say "60 samples"
    #: rather than "about a minute".
    sample_period_s: float | None = None
    window_s: float | None = None


class TurnStarted(Payload):
    role: Literal["user", "assistant"]
    text: str
    #: Display names of the files attached to this turn, in the order they were picked. Names and
    #: not paths or contents: the window paints what the person chose to attach, and a transcript
    #: that echoed a full path would be showing them a location they never typed. The path reaches
    #: the model, in the turn's own text (``store/attachments.py``).
    attachments: tuple[str, ...] = ()
    #: Set when the turn belongs to a scheduled job rather than to a person. The turn is real
    #: — it streams, it can raise an approval card, it holds the one inference slot — and the
    #: window that painted the conversation must still know not to file its answer between the
    #: user's own messages. Without this field the only way to tell is a turn id the UI has no
    #: way to look up, and a job's output landing in the middle of a conversation is the failure
    #: mode the run log exists to avoid.
    job_id: str | None = None
    #: Set when the turn belongs to a conversation-queue worker rather than to a person
    #: (ADR-202). The turn is real — it streams, it can raise an approval card, its window must
    #: not file its answer between the user's own messages — but unlike a scheduled job's it is
    #: filed in a conversation of its own, and this id is what lets the queue panel follow it and
    #: what tells the transcript code "this stream belongs to the queue, not to this panel".
    queue_id: str | None = None


class StatusPhase(Payload):
    """Coarse progress only. Reasoning text never reaches the UI (ADR-004)."""

    phase: Phase
    elapsed_s: float | None = None
    tokens: int | None = None


class TokenDelta(Payload):
    text: str


class ThinkingDelta(Payload):
    """One piece of the model's own reasoning, for the window that asked for it (ADR-087).

    The only frame in this file that can carry reasoning text, and it is gated three ways:
    it exists only while ``thinking.show`` is on, it is never buffered by the bus (so a
    reconnect cannot replay traces nobody asked to see), and it is never stored or logged.
    A turn's thinking is on screen while it streams and is gone afterwards — there is no
    column for it, on purpose: ADR-004's rule that traces stop at the provider boundary
    survives everywhere except the one surface a person opened with their own click.
    """

    text: str


class TurnCompleted(Payload):
    """How a turn ended.

    ``stopped_reason`` is set when the **runtime** ended the tool loop rather than the model
    finishing with it — ``tool_round_limit`` or ``tool_repeat_limit`` — and the answer that follows
    is written from the results gathered up to that point. It travels on the completed turn because
    the alternative is a confident partial answer with nothing on screen saying it is partial.
    ``stopped_at_rounds`` is the round count it stopped at, which for a ceiling is the ceiling.

    ``images`` and ``picture_problems`` are the answer's own picture references, resolved and read
    by ``answer_pictures.py`` before this frame is built — see ``TranscriptMessage``, which carries
    the same two for a conversation a window is restoring. They travel on the terminal frame for the
    same reason ``TurnStarted.attachments`` carries names: it is the frame that closes the turn the
    person is watching, so the picture is on screen while the answer is, not only after a reconnect.
    """

    finish_reason: FinishReason
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    duration_s: float | None = None
    stopped_reason: str | None = None
    stopped_at_rounds: int | None = None
    #: Headroom over the four the reader enforces, exactly as ``ToolFinished.images`` keeps it: a
    #: producer that forgot the promise fails at validation rather than at the socket's frame limit.
    images: tuple[ToolImage, ...] = Field(default=(), max_length=8)
    #: One sentence per reference that did not become a picture, naming the file and why.
    picture_problems: tuple[str, ...] = Field(default=(), max_length=16)


class TranscriptToolCall(Payload):
    """One call a stored turn made, as the UI needs it (ADR-111).

    The facts ``tool.started`` and ``tool.finished`` carry, folded into one row because this is a
    record of something that already ended: there is no running state to merge into, no
    ``tool.parked`` wait to attach, and no picture to open an answer box for. ``turn_id`` is the
    join key for the same reason ADR-074 made it one — a call belongs to a turn, and matching on
    anything looser hangs it on an unrelated answer.

    No ``content``: what a call returned is what the model was fed, and it can quote a page, a file
    or a command's output. The log's record of a conversation stays what the model *said*.

    No ``images`` either, and that one is worth stating in the wire contract because it is the
    sentence a reader would otherwise guess wrong: a picture a tool produced is base64 for the
    window and nothing else (ADR-070), and the table behind this row takes one entry per call. A
    restart therefore still loses a tool's screenshot **unless** the answer's own text names the
    file it was written to, which is the path ADR-099 re-derives from disk on every read. "The
    activity survives a restart" does not mean "every picture survives a restart".
    """

    turn_id: str
    tool: str
    #: The server the name resolved against. Empty means the name resolved to nothing at all — a
    #: refusal this record still keeps, because a permission system that only records what it
    #: allowed is indistinguishable from one that allowed everything.
    server: str = ""
    effect: ToolEffect
    args_summary: str = ""
    ok: bool
    duration_ms: int
    error: str = ""
    approval: str = ""
    #: When the turn that made this call was **recorded**, which is not when the call ran: the
    #: runtime hands the whole turn over once it has settled, and the store keeps no per-call clock.
    #: The order within a turn is the frame's own order, not a comparison of these stamps.
    created_at: str


class TranscriptMessage(Payload):
    """One stored row, as the UI needs it.

    ``state`` travels instead of a prose marker: the raw log holds what was actually said,
    and how a truncated answer is *presented* is the UI's decision. The model-facing
    history gets ``INTERRUPTED_MARKER``; the UI gets this.
    """

    role: Role
    text: str
    state: MessageState
    turn_id: str | None = None
    model: str | None = None
    created_at: str
    #: Same rule as ``TurnStarted.attachments``: names, so a window reconnecting paints the same
    #: conversation it had on screen, including the files that went with a message.
    attachments: tuple[str, ...] = ()
    #: The pictures this row's own text points at, read out of the working directory by
    #: ``answer_pictures.py`` and sent as bytes. A reference in model text is a claim about a file,
    #: and the window cannot check claims: it is granted no file APIs and its CSP loads media from
    #: itself only (``img-src 'self' data:``). So the claim is checked where a path is a thing this
    #: process can contain, and what reaches the page is ``ToolImage`` — the same shape a tool's
    #: picture arrives in — with no path in it.
    #:
    #: Re-derived from the stored text on every read rather than stored beside it, which is
    #: what keeps ``messages`` append-only at this row's real record: what the model said. A
    #: file deleted since the turn is then reported as missing rather than painted from a
    #: copy nobody made.
    images: tuple[ToolImage, ...] = Field(default=(), max_length=8)
    #: Why a reference did not become a picture, one sentence each, naming the file and not the
    #: directory it sits in. Silence here would read as "there was no picture", which is the wrong
    #: answer in every case — above all the common one, where the model named a file it never wrote.
    picture_problems: tuple[str, ...] = Field(default=(), max_length=16)


class ConversationTranscript(Payload):
    """The stored conversation, oldest first — what a fresh page paints.

    Connection state, not a bus event: it is built per socket, never enters the replay
    buffer, and carries the bus cursor as its ``seq`` exactly as ``session.hello`` does.
    """

    conversation_id: str
    messages: tuple[TranscriptMessage, ...] = ()
    #: What the turns this frame paints did, oldest first (ADR-111). Connection state exactly like
    #: the messages beside it: built per socket, never in the replay buffer, and a window that
    #: already has this conversation on screen does not paint it again. Bounded at the store
    #: (``TRANSCRIPT_TOOL_CALLS_LIMIT`` = 60); the ceiling here is the doubled guard the images
    #: fields use — a producer that forgot the promise fails at validation, not at the socket.
    tool_calls: tuple[TranscriptToolCall, ...] = Field(default=(), max_length=120)
    truncated: bool = False


class ConversationStarted(Payload):
    """A conversation was closed and a new one opened.

    A bus event rather than a per-socket frame like ``conversation.transcript``, and with
    ``replay=False``: every window has to see the transcript it is showing become history at the
    same moment the store says it is, and a reconnect gets the new conversation from its own
    transcript frame instead of a replayed boundary from an hour ago.

    ``closed_messages`` is the count the store had behind it, not a length of whatever the UI
    happens to be displaying — the panel is capped at ``TRANSCRIPT_LIMIT`` rows and a closed
    conversation may hold more than that.

    ``conversation_id`` is absent when nothing started, and ``problem`` then says why: a turn that
    would not settle, or a build with no store to close.

    ``cancelled_turn`` says the boundary was paid for: a turn was in flight, was stopped, and its
    exchange was filed under the conversation being closed rather than the new one. It travels
    here because the fact belongs to the boundary — a window that shows "started a new
    conversation" without saying a running answer was stopped with it is describing half of what
    happened.
    """

    conversation_id: str | None = None
    at: str = Field(default_factory=now_iso)
    closed_conversation_id: str | None = None
    closed_messages: int = 0
    problem: str | None = None
    cancelled_turn: bool = False


class ConversationLoaded(Payload):
    """An older conversation became the one this process writes to, and its rows are on screen.

    The mirror of :class:`ConversationStarted`: the append target moved, and every window has to see
    the transcript it is showing replaced at the same moment the store says it is. A bus event with
    ``replay=False`` for the same reason — a window that reconnects gets whatever is current from
    its own ``conversation.transcript`` frame, and replaying a load from an hour ago would replace a
    transcript that is already right.

    The rows ride on the frame rather than being re-read by each window, because there is no command
    that asks for a transcript: that frame is connection state, built per socket at hello. A window
    told to go and fetch its own conversation would have to reconnect, and a reconnect is told the
    conversation it has just loaded has been left. The same ``TRANSCRIPT_LIMIT`` bounds the rows
    here as there, and ``truncated`` says the same thing it says there.

    ``conversation_id`` is absent when nothing was loaded, and ``problem`` then says why — an id
    this build did not write, a conversation that is not here, the one already being written to, or
    a turn that would not settle. ``cancelled_turn`` carries the same fact it carries on the
    boundary frame: an answer that was still running was stopped to take the conversation away from
    it.
    """

    conversation_id: str | None = None
    at: str = Field(default_factory=now_iso)
    messages: tuple[TranscriptMessage, ...] = ()
    #: The loaded conversation's own activity, on the same terms and with the same bound as
    #: ``ConversationTranscript.tool_calls``. It rides here because no command asks for a
    #: transcript: a window opening an older conversation gets its calls with it, or the
    #: conversation it just adopted would be the one thing on screen whose history the window
    #: cannot show (ADR-111).
    tool_calls: tuple[TranscriptToolCall, ...] = Field(default=(), max_length=120)
    truncated: bool = False
    #: Rows the loaded conversation holds in total, which may be more than ``messages`` carries —
    #: the same difference ``ConversationStarted.closed_messages`` draws.
    loaded_messages: int = 0
    problem: str | None = None
    cancelled_turn: bool = False


class HistoryConversation(Payload):
    """One conversation in the history list.

    ``snippet`` is the first line of the first thing said in it, which is how the list tells its
    rows apart: ``conversations.title`` has never been written with anything but its default, so a
    name column would be the word "Conversation" once per row (see
    ``ConversationNewCommand`` for why no command writes it).

    ``episodes`` is what the overnight pass has not consolidated from this conversation yet, and it
    is on the row because deleting the conversation deletes those episodes with it — the schema
    cascades them. A list that hid that number would let a person throw away a conversation and
    discover the journal's count moved afterwards.
    """

    id: str
    created_at: str
    updated_at: str
    messages: int
    snippet: str = ""
    attachments: int = 0
    episodes: int = 0
    active: bool = False


class HistorySurface(Payload):
    """The conversation list, as one snapshot — the same shape every other panel paints from.

    A state frame, so the bus never buffers it (``server.bus.STATE_TYPES``) and a window that
    connects mid-session is not shown a list from before a delete another window made.

    ``notice`` carries what the last delete or export *did*, in one sentence the panel prints over
    the list: "deleted 5 message(s), 2 attached file(s) and 1 episode the overnight pass had not
    finished with", or "wrote C:\\...\\exports\\2026-10-25-c_11faf…md". It is on the surface rather
    than in its own frame because the list and the sentence have to agree — a separate
    acknowledgement can arrive for a list the panel no longer shows.

    ``exports_dir`` is where exports land, named so the person can find the file afterwards. Empty
    means this build has no exports directory, and an export request is refused with that fact.
    """

    conversations: tuple[HistoryConversation, ...] = ()
    total: int = 0
    limit: int = 50
    offset: int = 0
    exports_dir: str = ""
    notice: str = ""
    problem: str = ""


class SecurityGrantEvent(Payload):
    """One ACT on one session grant — a permission given, or taken back — as the journal kept it.

    ADR-194's new half. The grant itself stays memory-only, exactly as
    ``permissions/approvals.py`` has always law'd it; what these rows carry is that an act
    happened, when, and against which qualified name — "trace all approved grants by the
    user" is a question about acts, and an act once taken cannot be un-taken, which is why
    the v15 trigger blocks UPDATE here as ``tool_calls``' does. ``event`` is the v15 CHECK's
    two-word vocabulary; ``tool`` is the qualified name the ledger keys its grant under,
    written by the ledger at the mutation point — no message on this socket can name a grant,
    and none needs to. ``effect`` rides along because the panel has to be able to say what
    KIND of permission was given without re-resolving a registry that may have changed since
    the act.
    """

    id: int
    event: Literal["granted", "revoked"]
    tool: str
    effect: ToolEffect
    created_at: str


class SecurityGatedCall(Payload):
    """One settled call a person was ASKED about — the second half of the person's ask:
    "all commande that have been executed using this grant".

    These rows are not new: v10's ``tool_calls`` already carries the ``approval`` column, and
    the store's read predicate (``approval != ''``) selects exactly the calls a card was drawn
    for — allowed, allowed-for-session, denied, and expired alike, because a call someone
    refused is security history too. The transcript-only fields stay off this frame
    (``duration_ms``, ``position``): this panel asks what ran under which answer, not how long
    it took; that is the transcript's question and the transcript already answers it.
    ``approval`` is the column's own vocabulary — ``allow``, ``deny``, ``expired``, ``session``
    — as a ``str`` for the reason ``TranscriptToolCall.approval`` is one, and ``args_summary``
    is v10's write-time scrub: the arguments can hold a password a person typed into a form,
    and this is not the frame where that changes.
    """

    id: int
    conversation_id: str
    turn_id: str
    tool: str
    server: str
    effect: ToolEffect
    args_summary: str
    ok: bool
    approval: str
    error: str
    created_at: str


class SecurityRepeatStop(Payload):
    """One call the repeat guard refused before it ran (ADR-200), as the panel lists it.

    The row testifies to a refusal, not to an act: there is no ``server``, no ``effect`` gate
    and no ``ok`` result to carry, because the guard's whole point is that the call never
    resolved. ``args_summary`` is v10's write-time scrub all the way through — the guard
    rendered it with ``summarise_arguments`` at the moment it spoke — and ``repeats`` is the
    count it refused at: the Nth identical request in this conversation.
    """

    id: int
    conversation_id: str
    turn_id: str
    tool: str
    args_summary: str
    repeats: int
    created_at: str


class SecuritySurface(Payload):
    """The journal, the gated calls and the guard's refusals, as one snapshot — the shape
    every panel paints from.

    A state frame: the bus never buffers it (``server.bus.STATE_TYPES``), and for this panel the
    law is sharper than for the others — a reconnect replaying an old frame would paint a
    standing permission that another window revoked two minutes ago. Not in ``session.hello``
    either, on ``history.state``'s reasoning: the journal grows for the life of the machine,
    and a window that never opens the drawer should not pay for it in every handshake.

    ONE window over every half (``since``), and one paging bound over every read (``limit``):
    the person's ask reads as one question — grants, what ran on them, and what the repeat
    guard refused — and a panel that painted this page's grants against that page's calls
    would be answering a question nobody asked. ADR-200 added the third list (``repeats``) and
    it inherited the law rather than negotiating a new one. The totals may differ; all three
    carry the window, which is ADR-192's pager law restated at read time: since the 30-day
    window is a setting (fork (a) of the person's decision — a READ bound; nothing is deleted
    by it), a total that counted past the window would lie about what this list claims to cover.

    ``since`` is the panel's own scope sentence — the stamp the read was taken from — printed
    so the person knows what the frame is NOT claiming about the time before it. Empty, with
    a ``problem`` naming the reason, on a build with no journal.
    """

    events: tuple[SecurityGrantEvent, ...] = ()
    events_total: int = 0
    calls: tuple[SecurityGatedCall, ...] = ()
    calls_total: int = 0
    repeats: tuple[SecurityRepeatStop, ...] = ()
    repeats_total: int = 0
    limit: int = 50
    offset: int = 0
    since: str = ""
    problem: str = ""


class TurnCancelled(Payload):
    """How a stopped turn ended, and the pictures its partial answer points at.

    The two picture fields are on every terminal event rather than only on ``turn.completed``,
    because the store derives them from the stored text whatever the row's state. An answer that
    showed no picture while it streamed and one after a restart is a difference nobody can
    explain. See ``TurnCompleted`` for what the fields are.
    """

    cancelled_by: Literal["user", "system", "timeout"]
    images: tuple[ToolImage, ...] = Field(default=(), max_length=8)
    picture_problems: tuple[str, ...] = Field(default=(), max_length=16)


class TurnFailed(Payload):
    code: str
    message: str
    retryable: bool = False
    #: The same two as ``TurnCompleted``, for the partial answer a failed turn keeps on screen.
    images: tuple[ToolImage, ...] = Field(default=(), max_length=8)
    picture_problems: tuple[str, ...] = Field(default=(), max_length=16)


class SettingsUpdated(Payload):
    """What a settings patch changed, and whether it reached the disk.

    ``persisted`` is a field rather than an assumption: a value that is live in this
    process but could not be written out is a different outcome from a saved one, and the
    UI has to be able to tell the user which it is showing.

    A credential is **not** in ``changed`` — the path is, with an empty value — and appears
    instead in ``secrets`` when it ended up non-empty. The panel asked for the change, not for
    the key: a value written back into the page that typed it is a value any script in that page
    can read, which is exactly why ``SettingDescription`` never carries one either. ``secrets`` is
    what lets the row say "set" without the page ever holding the thing.

    ``staged`` (ADR-051) is kept apart from ``changed`` for the same reason the settings service
    keeps them apart: one is a value this process is using now, the other is a value the next launch
    will use. A panel handed them in one dict would put "saved" under a row that is still running
    with the old value, which is the exact misunderstanding the greyed-out row used to cause.
    ``staged_secrets`` is the same rule applied to it — and empty in every case this build can
    produce, because all three credentials are live settings and so are never staged. It exists so
    that the masking is one code path rather than one that remembers which half of the report could
    hold a key.

    ``pending`` is the whole set waiting for a restart after this patch, not the part this patch
    added. A withdrawal is the case that needs it: putting a row back to what the process already
    runs with stages nothing and changes nothing, so a delta would report an empty frame and leave
    every window still showing the staged value, still offering a restart that would achieve
    nothing. State travels as a surface (ADR-016), and this is state.

    ``rows`` re-describes the paths this patch touched, and it is here because a value is not the
    whole of a row. A window folds ``changed`` into the description it already holds, which keeps
    every other field of that description — and for a row whose stored value is a placeholder, the
    fields that move *with* the value are exactly the ones a delta cannot carry: what the process
    really uses, and the patch that would put the built-in back. Measured 2026-11-01 in the dev
    window without this field: clearing the system prompt reached the file and the process
    (``settings changed: system_prompt=''``) while the panel went on showing the 505 characters of
    the prompt that had just been removed, because the row it was drawing still carried the
    ``effective`` from before the patch. Describing the touched paths again is also what keeps a
    later field from arriving already stale. Secrets are masked by ``describe()`` itself, so a
    fresh row is no more able to carry a key than the original one was.
    """

    changed: dict[str, Any]
    persisted: bool
    secrets: tuple[str, ...] = ()
    staged: dict[str, Any] = Field(default_factory=dict)
    staged_secrets: tuple[str, ...] = ()
    pending: dict[str, Any] = Field(default_factory=dict)
    pending_secrets: tuple[str, ...] = ()
    rows: tuple[SettingDescription, ...] = ()


class SettingsRestarting(Payload):
    """The process is about to exit so the shell can relaunch it with what was staged.

    Published before the shutdown starts, so the window can say "restarting" instead of "connection
    lost" — the two look identical from the page's side otherwise, and one of them is a thing the
    person asked for. Not a state frame: a frame that outlives the process it describes would tell a
    later window that a restart is still in progress.

    ``paths`` names what was waiting, which is the same list the panel already holds. It is on the
    wire anyway because a second window has no other way to learn why the first one is about to
    disappear, and a surface that disagrees with itself about a restart is worse than one that says
    too much.
    """

    paths: tuple[str, ...] = ()


class SettingsRejected(Payload):
    """A patch that changed nothing, and why. Emitted instead of dropping it quietly."""

    reason: str
    fields: tuple[str, ...] = ()


class HelpOpened(Payload):
    """The help was handed to the operating system, and what it was handed.

    The wording is deliberately "handed", not "opened": this process asks Windows to open a file
    with whatever it has associated with it, and it can confirm the request was accepted, not that
    a window appeared on someone's screen. A button that promised the second would be claiming
    something no local call can observe.

    ``path`` is the file that was handed over. It is a path on this machine, not a secret — the
    same path the person could open from the file manager themselves — and it is on the wire so a
    second window, or a remote support session, can tell which build's help is being read: a
    packaged build's help lives inside the package, and a development one's lives in the repository.
    """

    path: str


class HelpRefused(Payload):
    """The help could not be handed over, and why.

    Emitted instead of the button doing nothing. The two real cases are a build that ships no help
    directory and an operating system that refuses the request, and they need different sentences:
    one is a broken package, the other is a machine with no browser associated with HTML files.
    """

    reason: str


# --------------------------------------------------------------------------- what this build is
#
# The About panel (ADR-071) is the one surface in this protocol whose subject is the *build* rather
# than a thing the build does, so every field here is something the process read off its own files.
# That is why each of them carries a way to say "I could not read it": a panel that prints a blank
# where a version should be is indistinguishable from a version that is blank, and the second is a
# sentence nobody would believe about a program that is running.


class AboutManifest(Payload):
    """One manifest this build found, and the version it declares.

    Four files declare a version, and all four are sent rather than one: they are edited by
    different hands (a Python dependency bump, an npm install, a Tauri config, a cargo manifest) and
    the day they disagree, a single number on the screen would be a guess about which half of the
    build was rebuilt. ``version`` empty plus ``problem`` set is the panel saying which file it
    could not read, which in a packaged build is normal — a bundle carries no ``pyproject.toml``.
    """

    name: str
    #: The file itself, so a person with two checkouts can tell which one this window came from.
    path: str
    version: str = ""
    problem: str = ""


class AboutSource(Payload):
    """Where this build came from, and the date it can honestly name.

    ``origin`` is the field the panel reads first, because the *date* means something different in
    each case: ``build-info`` is a stamp written when the bundle was made, so ``built_at`` is a
    release date; ``git`` is a live read of a checkout, so ``commit_date`` is the newest commit's
    date and there is no build date at all; ``none`` is a build that cannot say, and ``reason``
    carries what it looked for. A panel that printed a file's modification time as "built on" would
    be reporting the moment the folder was copied — a date about a copy, not about the software.

    ``dirty`` is the honesty check on the whole panel: a window showing a commit hash while holding
    uncommitted changes is describing a build that does not exist.
    """

    origin: Literal["build-info", "git", "none"]
    commit: str = ""
    #: ISO 8601 with the author's offset, straight from git. Empty when the route has no such date.
    commit_date: str = ""
    #: ISO 8601, and only ever set for a stamped bundle. See the class docstring.
    built_at: str = ""
    #: How many commits the tree holds. 0 means the route could not count, not that there are none.
    commits: int = 0
    dirty: bool = False
    reason: str = ""


class AboutLicenceRow(Payload):
    """One component outside the permissive set, and what has to be done about it.

    Deliberately not the whole component list: the report this comes from names 400-plus crates, and
    a panel that scrolled through all of them would bury the handful that carry an obligation. The
    counts say how many there are; these rows are the ones a person has to read.
    """

    name: str
    version: str = ""
    #: Which part of the build carries it: ``python``, ``node_ui``, ``node_tools`` or ``rust``.
    kind: str = ""
    licence: str = ""
    #: Why it is here — what pulls it in, and what the obligation is. From the report's own notes.
    note: str = ""


class AboutLicences(Payload):
    """The licence report this build carries, read from its machine-readable block.

    Not re-derived when the panel opens. The walk behind those numbers covers a virtual
    environment and 400-plus crates, a packaged build has no environment to walk at all, and
    what a person should be shown is the measurement taken when the build was assembled — not
    whatever this machine happens to hold today. ``generated_at`` is on the wire for exactly
    that comparison: it is how the panel can say "this list is from the build" or "this list is
    older than the build".

    ``problem`` set with ``path`` empty means the build carries no report; ``path`` set with
    ``problem`` naming a missing block means the file is there and stale, which is a different fix.
    """

    path: str = ""
    generated_at: str = ""
    #: permissive / review / unread / first-party, and one entry per part of the build.
    counts: dict[str, int] = Field(default_factory=dict)
    review: tuple[AboutLicenceRow, ...] = ()
    #: Why the unread ones are unread, as the report says it: reason → how many. A bare "164 could
    #: not be read" invites the reading "164 components are a legal problem", when the honest
    #: reading is "155 of them are not in the local registry cache and 9 were never unpacked here".
    unread_reasons: dict[str, int] = Field(default_factory=dict)
    problem: str = ""


class AboutCredit(Payload):
    """One group of the people, agents and models this build is the work of.

    Sent from the backend rather than typed into the component, so that the window, the help page
    and the tests are all checking one sentence instead of three that can drift apart.
    """

    #: ``people``, ``agents`` or ``models``.
    group: str
    who: str
    what: str


class AboutState(Payload):
    """Everything the About panel paints, in one frame.

    Sent in answer to ``about.refresh``, which the panel asks for as it opens — and unlike the job
    list or the memory surface, not carried in ``hello``. The reason is that nothing else in the
    window paints from it: a panel nobody can see until they open it has no stale state to be
    stale about, and a build's version and licence list change when the *build* changes, which
    takes the process down and brings it back with a fresh frame anyway. The refresh still earns
    its keep for the rarer case: a window left open across a rebuild of the report file should
    show the new list rather than the one it read when it opened.
    """

    #: The version this process was started with (``maximus.__version__``), which is the one number
    #: that is certain even when every manifest is unreadable.
    version: str
    #: When this process started, ISO 8601 with offset — the panel's "running since", which is the
    #: only date a development run can name without qualification.
    started_at: str
    manifests: tuple[AboutManifest, ...] = ()
    source: AboutSource
    licences: AboutLicences
    credits: tuple[AboutCredit, ...] = ()


class AboutReport(Payload):
    """The licence report was handed to the operating system, or could not be.

    One payload for both outcomes rather than two, because the panel treats them the same way:
    print ``detail``. The distinction that matters, "the file is not in this build" versus "the
    operating system refused", is already in the sentence. ``handed`` not ``opened``, for the reason
    ``HelpOpened`` says the same: this process can confirm the request was accepted, not that a
    window appeared, and a report is a markdown file, so what opens it is whatever the person has
    associated with that extension.
    """

    handed: bool
    detail: str


class CommandFailed(Payload):
    """A command this process took on and then failed to carry out, unplanned.

    Every command family here already answers its own refusals — ``settings.rejected``,
    ``mcp.rejected``, ``skills.rejected`` — which is what makes a *planned* "no" visible. What had
    no answer was the unplanned one: a service raising an exception nobody wrote a handler for used
    to take the socket down with it, so the person saw the window drop and reconnect rather than
    seeing that the click they made failed. This frame is the last-resort answer for that case, and
    for a frame that never parsed as a command at all.

    ``reason`` is a sentence for the person, not a traceback: the traceback belongs to the log, and
    a stack frame on the wire is a path and a local variable name shown to a page that has no use
    for either.
    """

    #: The command type that failed, or the frame's own type when the frame never reached a command.
    command: str
    reason: str


# --------------------------------------------------------------------------- documents (ADR-162)


class DocumentsSourceSummary(Payload):
    """One standing root, and what the store currently says about the files under it.

    The per-root numbers ride because the panel's source rows are where a person decides which
    corpus to look at — "148 indexed, 41 failed" on the row itself is the difference between a
    list of directories and a picture of what the index did to each one. They come from
    ``DocumentsStore.counts``, the same query the header reads, so the two can never disagree.
    """

    root: str
    added_at: str
    indexed: int = 0
    failed: int = 0
    skipped: int = 0
    chunks: int = 0


class DocumentsRunSummary(Payload):
    """What the last walk this process ran did, in ``IndexReport``'s numbers.

    Not a journal: the per-file truth lives in ``doc_files`` and comes back through
    ``documents.files``. This is the run's own arithmetic — and the pair the decision pins is
    ``chunks`` here against ``points_count`` on the surface: the run's claim and the
    collection's receipt, printed next to each other because ADR-161 measured why (the count a
    Qdrant collection reports is only trustworthy as a receipt when every write carried
    ``wait=true``, and it does now).
    """

    root: str
    seen: int = 0
    unchanged: int = 0
    indexed: int = 0
    chunks: int = 0
    skipped: int = 0
    retired: int = 0
    failures: int = 0
    #: The person pressed Stop and the walk came to a file boundary. An outcome, not a failure:
    #: the panel must not call a stopped walk "up to date", and must not colour it red either.
    stopped: bool = False
    #: The sentence if the run could not start at all (database down, weights unloadable).
    fatal: str = ""
    finished_at: str = ""


class DocumentsSurface(Payload):
    """The Documents panel's whole paint, snapshot-shaped, like every other panel's.

    The three booleans are the panel's *sentences*, and they are on the surface rather than
    only in refusals because the panel opens on ``session.hello``: a person who switched
    ``rag.enabled`` on but has not restarted yet, and a person on a build without the ``[rag]``
    extra, are two different problems, and the drawer has to say which one it is looking at
    before anyone clicks anything (ADR-162: "`rag.enabled` off is a sentence, not a dead end").

    ``problem`` carries the last refusal this process gave — the second root refused while one
    walks, a path that is not a directory, a database that did not answer — verbatim, because
    refusal sentences are written by the backend to be printed (``command.failed`` idiom).
    """

    sources: tuple[DocumentsSourceSummary, ...] = ()
    #: The root a walk is running for right now, or ``""``. One walk at a time is the decision;
    #: this field is what makes it visible instead of merely enforced.
    running_root: str = ""
    #: Stop was asked and the walk has not reached the file boundary yet. The panel needs this
    #: because the honest worst-case wait is the 120 s extractor wall, and a button that just
    #: stops saying "Stop" would read as the press having done nothing.
    stopping: bool = False
    enabled: bool = False
    extra_present: bool = False
    #: The collection the walks write to — named because a "drop this collection" question
    #: (ADR-161's throwaway law) has to be answerable about *some* named collection.
    collection: str = ""
    #: What the collection itself reported, read once at the end of the last walk (or at the
    #: panel's first open — ``availability``), and cleared when a removal moves the vectors.
    #: ``None`` means nobody has counted since this process started, which is a different
    #: sentence from 0.
    points_count: int | None = None
    #: The database's own line — what :func:`~rag.qdrant.availability` last answered, verbatim.
    #: Empty means nobody has asked yet; the panel opens and asks once. This is the line ADR-160
    #: wrote the startup log for, now on the panel that can act on it.
    database: str = ""
    last_run: DocumentsRunSummary | None = None
    problem: str | None = None

    # ---------------------------------------------------------------- night clock (ADR-165)
    # These six ride on THIS surface, not a frame of their own, because one object — the
    # service — publishes the panel's state; a second publisher is two truths about the same
    # drawer. They mirror ``DreamSurface``'s clock fields deliberately: same words, same
    # ``None``-means-unanswered shape, so the window has one clock vocabulary to learn.

    #: The night clock's configured hour, ``""`` when the person switched it off — dream's
    #: spelling, carried here because the panel's "run automatically" tick works the same way.
    schedule: str = ""
    #: ``[documents].enabled``: whether this build armed a clock at all. Separate from
    #: ``enabled`` above (that is ``rag.enabled``, the retrieval layer) because a person can
    #: index by day and refuse to let the CPU walk at night, and the panel has to tell those
    #: apart without touching either switch.
    schedule_enabled: bool = False
    #: The fire waits while the assistant is busy. True by default: a corpus walk is CPU and
    #: disk work, but a turn the person is watching outranks it.
    idle_only: bool = True
    #: A night the machine slept through is made up at the next launch, inside the grace.
    catch_up: bool = True
    #: When the clock will fire next, if it is armed at all — ``None`` is "no fire is planned",
    #: which the panel must never paint as a time.
    next_run_at: str | None = None
    #: ``started_at`` of the newest ``doc_runs`` row: did last night's fire run at all.
    #: ``None`` means the ledger is empty, not that last night failed.
    last_run_at: str | None = None


class DocumentsFileRow(Payload):
    """One file's verdict, in the store's words.

    ``status`` is spelled here rather than imported from ``store/documents.py`` because that
    module imports this one (``now_iso``) — an import the other way would be a cycle. The
    spellings — this class, that column, and :class:`DocumentsMapNode` since ADR-170 — are
    pinned equal by ``test_the_panel_and_the_store_agree_on_file_status``, which reads them
    out of the definitions rather than restating one more time.
    """

    path: str
    status: Literal["indexed", "failed", "skipped"]
    chunks: int = 0
    #: ``extract.py``'s own refusal sentence, or the walker's ceiling/owner-file sentence, carried
    #: through the store unchanged — this is the text the panel prints, and the reason the row
    #: exists rather than a count.
    error: str = ""
    size: int = 0
    indexed_at: str = ""


class DocumentsFiles(Payload):
    """One root's file rows — the answer to one request, paged like history's list.

    Not a state frame and published with ``replay=False``: it is a page of a table that moves
    during a walk, and a reconnect replaying a stale page over a live panel is the stale-delta
    failure the surfaces exist to prevent, in list form.

    ``root`` is the folder this page belongs to — or ``""`` for a cross-corpus page (ADR-167's
    search, and the answer a per-file press rides back is still scoped to its own root). The
    panel's heading reads these two fields to say *what this list is*: a root names it, an
    empty root with a query says "matching", an empty root with no query would be every row.
    """

    root: str
    files: tuple[DocumentsFileRow, ...] = ()
    #: The store's own ``truncated`` half — 500 rows is the cap, and "these are the last 500"
    #: is a sentence the panel says rather than a silence it keeps.
    truncated: bool = False
    counts: dict[str, int] = Field(default_factory=dict)
    #: The search that produced this page, echoed verbatim (ADR-167); "" for a per-root page.
    query: str = ""


#: The projections the map may draw, spelled ONCE here for both halves of the wire (the
#: ask names one, the frame echoes the one that drew). ``rag/map.py`` keeps its own
#: ``LAYOUTS`` tuple because that module is pure math and imports nothing from here —
#: test_wire_docs pins the two spellings equal, which is the law that keeps "one place"
#: from silently becoming two. ``galaxies`` joined fourth, and as the ask's DEFAULT
#: (ADR-180): a UMAP pass over the whole corpus plus a rigid-body pass that places each
#: HDBSCAN community as one cluster — it travels through the same lazy doors as ``umap``
#: (it IS UMAP underneath), and the echo names it only when it actually drew.
MapLayout = Literal["pca", "tsne", "umap", "galaxies"]


class DocumentsMapLink(Payload):
    """One cosine edge between two plotted files (ADR-170): who is near whom, and how near.

    ``sim`` is the file-level cosine the map math actually measured, reported as read: a pair
    below the floor has no link at all, and the panel draws what these lists say and decorates
    nothing beyond them.
    """

    path: str
    sim: float = Field(ge=-1.0, le=1.0)


class DocumentsMapNode(Payload):
    """One indexed FILE on the map — a file, not a chunk (ADR-170).

    The collection holds chunks; :mod:`rag.map` aggregates each path's chunk vectors into one
    position, and the store's row is what says the file exists to be plotted (the corpus law of
    166/167: the collection alone is not the corpus). The coordinates are unit-ball PCA output —
    *a* projection of where the vectors actually sit, not "the meaning", and no surface may
    claim otherwise. ``status``/``chunks``/``size`` ride from the store row verbatim, so the
    ball and the file list print the same verdict about the same file.

    ``status`` carries the same spelled-here Literal as :class:`DocumentsFileRow` for the same
    spelled-here reason (no import from ``store/documents.py`` — that module imports this one);
    the spellings — store, this class, and that one — are pinned equal by
    ``test_the_panel_and_the_store_agree_on_file_status``, which reads them and restates none.

    ``distance`` (ADR-176) is the semantic distance the balls are coloured by: ``1 - cosine``
    against the search query while a ranking ran, against the centroid of the DRAWN units
    otherwise — born in :mod:`rag.map` from the real vectors, never from the drawn coordinates
    (the 2026-11-11 feasibility probe measured |r| = 0.257 between a ball's drawn radius and
    its true distance, which is the sentence that keeps this number on the wire instead of a
    client-side computation). ``ge=0.0, le=2.0`` states the theorem the way 172's ``le=1.0``
    states that of a cosine — the cosine is clamped where it is born, so a negative distance
    (the -2.2e-16 a twin against its own query would answer unclamped) has no honest birth,
    and the validator is the receipt, not a preference to loosen. Required, no default: a
    conversion site that forgets it reddens at the door, not as a ball quietly drawn purple.

    ``community`` (ADR-180) is the corpus community the file belongs to: an integer
    ``0..community_count-1`` ordered by community SIZE (largest first — the ordering that
    makes the number a palette position, not an accident of HDBSCAN's internals), or ``-1``
    for a field star: a point HDBSCAN refused to claim, and every file when no partition
    ran. Like ``distance`` it is born in :mod:`rag.map`, and over the FULL plottable set —
    before the rank, the person's floor and the cap touch anything — because membership is
    a property of the collection, not of the slice being drawn: the same corpus answers the
    same community numbers to every ask, so a star's hue cannot flicker between presses.
    Required, no default, 176's reason moved whole: a conversion site that forgets it must
    redden at the door, not draw a whole corpus in field-star grey. ``ge=-1`` states the
    domain — ``-1`` is the only negative this law admits.
    """

    path: str
    root: str
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    chunks: int = 0
    size: int = 0
    status: Literal["indexed", "failed", "skipped"]
    distance: float = Field(ge=0.0, le=2.0)
    community: int = Field(ge=-1)
    neighbours: tuple[DocumentsMapLink, ...] = ()


class DocumentsMap(Payload):
    """The corpus as geometry — one ask, one answer (ADR-170).

    Page-shaped like :class:`DocumentsFiles`, for the identical reason: never replayed, because
    a map of a collection that moved during a walk, drawn over a live panel hours later, is the
    stale-delta failure in ball form — and re-asking is one click.

    ``points`` is the receipt beside the claim: every point the scroll returned, counted by the
    scroll itself, so "70 points plotted as 12 files" prints its own arithmetic — 161/162's law
    that a count and the claim it supports sit in one frame. ``truncated`` is the store's
    ``limit + 1`` honesty at the node cap: when the corpus outgrows the cap the frame says so
    instead of silently drawing a favourite subset and calling it the map.

    ADR-174's three receipts, same breath as the ask's two new fields:

    * ``layout`` echoes the projection that **actually drew** these coordinates — usually what
      the dropdown asked, honestly ``"pca"`` when a cloud too small for a neighbourhood or a
      runtime refusal made the asked layout impossible. The panel prints the echo, never the
      ask: a picture labelled with a name it did not answer to is a receipt lying about itself.
    * ``searched`` repeats the keywords this map was ranked by (``""`` = unranked), so a frame
      on the wire says whether the balls show the corpus or a search's slice of it.
    * ``search_files`` / ``search_best`` are the ranking's own count and best cosine — the
      overlap of the measured on/off bands (0.60—0.71 vs 0.45—0.53) is why no score floor was
      chosen, so the number rides beside the claim and the person judges. ``search_best``
      carries the ``ge=-1.0, le=1.0`` validator for 172's exact reason: the cosine is clamped
      where it is born (``rag/map.py``), and the validator stays the honest theorem, not a
      preference to be loosened when float overshoots.

    ADR-178's two more receipts — the bottom line must ANSWER the filter the person asked for,
    and it can only do that honestly if the frame separates the floor's cut from the cap's:

    * ``min_cosine`` echoes the floor that **actually applied** — the layout-echo law moved:
      a typed floor that no ranking ran behind (or none typed at all) echoes ``None``, and
      the panel's floor clause stays silent instead of claiming a cut that never happened.
    * ``search_kept`` counts the ranked files that cleared that floor BEFORE the cap cut the
      tail — the floor's receipt beside ``truncated``'s cap receipt, so the sentence can
      print "your floor kept 14 of 250, your cap drew 3" rather than one blended number.

    ADR-180's pair, same absence-not-null law pointed at the corpus itself:

    * ``community_count`` / ``noise_count`` report the community partition over the FULL
      plottable set — how many galaxies the corpus fell into, and how many stars stand
      outside them all (``0`` is a real answer: every file is a field star). They are
      corpus counts, never drawn-subset counts, so moving the cap or the floor moves no
      number here; and both stay ``None`` when no partition ran (too few files to
      cluster, or a refused run), so the legend says the corpus could not be grouped
      instead of claiming zero galaxies it never looked for.
    """

    nodes: tuple[DocumentsMapNode, ...] = ()
    points: int = 0
    truncated: bool = False
    layout: MapLayout = "pca"
    searched: str = ""
    search_files: int | None = None
    search_best: float | None = Field(default=None, ge=-1.0, le=1.0)
    min_cosine: float | None = Field(default=None, ge=-1.0, le=1.0)
    search_kept: int | None = Field(default=None, ge=0)
    community_count: int | None = Field(default=None, ge=0)
    noise_count: int | None = Field(default=None, ge=0)


class DocumentsPicked(Payload):
    """The folder chosen in the sidecar's own dialog — one answer to one
    ``documents.pick_folder`` press (ADR-172).

    Not a state frame, published with ``replay=False``: a pick replayed over a live
    panel hours later would paint a folder someone meant to add back then, and the
    standing intent must be the person's, pressed now — the same page-shaped honesty
    :class:`DocumentsMap` and :class:`DocumentsFiles` ship by.

    ``root`` is the chosen directory, or ``""`` for the cancel: the dialog closed
    without choosing, which is an answer and not a failure. **This frame adds
    nothing.** It carries a path the person's own hand picked out of their own
    directory tree; the write stays the ``documents.add_source`` press it always
    was, which is where the corpus law's existence check and keying live. That
    separation — dialog inert, press decisive — is the whole design of the pick.
    """

    root: str
    sentence: str


class PictureSaved(Payload):
    """The file written by one save press over a picture the page was showing (ADR-191).

    Not a state frame, published with ``replay=False``: it reports one press of one
    button at one moment, and a window that connects later has no enlarged picture of
    its own to hang the sentence on — ``DocumentsPicked``'s page-shaped honesty restated
    for the second dialog.

    ``path`` is the file the person named in the sidecar's own dialog, or ``""`` for
    the cancel: the dialog closed without choosing, which is an answer and not a
    failure. ``size_bytes`` counts the bytes actually written, so the sentence the
    person reads is a measurement and not an echo of what the frame sent. The failures
    this press can meet — no dialog in the build, bytes that sniff as no picture, an OS
    that refuses the write — answer through ``command.failed`` instead: those are faults
    of the attempt, not choices of the person, and the two postures must not share a
    frame.
    """

    path: str
    size_bytes: int
    sentence: str


class DocumentsProgress(Payload):
    """One boundary crossed in a walk that takes minutes to tens of minutes.

    The shape is ``dream.progress``'s, for the reason that precedent exists: a spinner over a
    socket that stays live is a lie about progress, and the measured cost here is ADR-161's
    547 s of extraction plus 16.5 min of embedding. ``status="file"`` fires once per file —
    the finest reporting the run's own per-file cost can afford to make cheap — and the
    counters are ``IndexReport``'s, so the frame restates no arithmetic of its own.

    Published with ``replay=False`` and deliberately *not* a state frame: a full-corpus walk
    is hundreds of small frames, and a replay buffer the size of ``server.ws_replay_size`` (the
    shipped default is 2048; the 256 this comment used to quote predates that field entirely)
    holding the last few hundred of them is a buffer that has evicted every turn frame a
    reconnecting window actually needs — and the size is a preference the person owns, so quoting
    one number as if it were law was the wrong shape for the sentence anyway.
    """

    root: str
    status: Literal["started", "file", "stopping", "stopped", "finished", "failed"]
    #: The file just finished, for ``status="file"`` — enough for the panel to show *what* the
    #: walk is on without shipping text, which stays as private as a turn's reasoning.
    path: str = ""
    seen: int = 0
    indexed: int = 0
    unchanged: int = 0
    skipped: int = 0
    chunks: int = 0
    failures: int = 0
    #: One sentence when there is a sentence: the fatal line, or the refusal that stopped a start.
    detail: str = ""


EVENT_MODELS: dict[str, type[Payload]] = {
    "session.hello": SessionHello,
    # Sent to one reconnecting socket, beside the hello and before the replay, when the cursor it
    # named sits behind the oldest frame the bus still holds. Not a bus event — the hole belongs to
    # this socket's reconnect and no other window has anything to do with it.
    "session.gap": SessionGap,
    "conversation.transcript": ConversationTranscript,
    "conversation.started": ConversationStarted,
    # The other half of the boundary: ``conversation.started`` opens an empty conversation, this one
    # adopts a stored one and carries its rows, because no command asks for a transcript.
    "conversation.loaded": ConversationLoaded,
    # The conversation list, painted on request rather than on connect: unlike the memory, dream,
    # jobs and skills surfaces this one is not a small piece of state a window needs before it can
    # draw the bar — it is a list that grows for as long as the machine is used, and a frame
    # carrying all of it on every connect would be the largest thing in the handshake. The chip is
    # gated on the ``history`` capability instead, and the list is asked for when the drawer opens.
    "history.state": HistorySurface,
    # The security journal's two halves, answered together on one ask (ADR-194). Painted on
    # request like the history list and for the same two reasons — the journal grows for the
    # life of the machine, and a frame replayed on reconnect would show a grant that another
    # window has since revoked. The panel itself is gated on the ``security`` capability.
    "security.state": SecuritySurface,
    "health.updated": HealthUpdated,
    # Asked for by a button, answered once. Deliberately not in ``STATE_TYPES``: see LlmTested.
    "llm.tested": LlmTested,
    # The settings panel's second probe (ADR-196), same reasoning: a measurement of one moment,
    # not a condition this process holds.
    "rag.tested": RagTested,
    # The engine's instrument panel. Replayed like the other surfaces, and deliberately not a
    # ``STATE_TYPES`` frame: it is a poll of something outside this process, so the bus holding
    # the last one is exactly right — a window that connects gets a reading that is at most one
    # poll interval stale, and says so through ``latency_ms``.
    "perf.status": PerfStatus,
    "turn.started": TurnStarted,
    "status.phase": StatusPhase,
    "token.delta": TokenDelta,
    # The model's own reasoning, and the only frame here that can carry it. Published only
    # while a window has asked (``thinking.show``) and never buffered — see
    # ``server.bus.NEVER_REPLAY_TYPES``, which exists because this is the one type where a
    # forgotten ``replay=False`` would be a leak rather than a stale number.
    "thinking.delta": ThinkingDelta,
    "turn.completed": TurnCompleted,
    "turn.cancelled": TurnCancelled,
    "turn.failed": TurnFailed,
    "settings.updated": SettingsUpdated,
    "settings.rejected": SettingsRejected,
    "settings.restarting": SettingsRestarting,
    "voice.state": VoiceStateUpdated,
    "voice.status": VoiceStatus,
    "voice.wake": VoiceWake,
    "voice.transcript": VoiceTranscript,
    "tool.started": ToolStarted,
    "tool.finished": ToolFinished,
    # Not a state frame: it describes one call in one turn, and a window that opens later has
    # no row to attach it to. It is replayable within the buffer for the same reason
    # ``tool.started`` is — a reconnect mid-wait should show the wait it missed, not a call that
    # looks like it never started.
    "tool.parked": ToolParked,
    "approval.requested": ApprovalRequested,
    "approval.decided": ApprovalDecided,
    # The whole grant list, not a delta, for the reason every other surface is a surface: two
    # windows and a late reconnect must not drift into disagreeing about what this process is
    # letting through. A state frame, so the bus never buffers it (``server.bus.STATE_TYPES``);
    # a window that connects mid-session gets the same list from ``session.hello`` instead.
    "approvals.state": ApprovalSurface,
    "memory.state": MemorySurface,
    "dream.state": DreamSurface,
    # The job list and its run log, as one snapshot. A state frame, so the bus never buffers it
    # (``server.bus.STATE_TYPES``) — a reconnect would otherwise paint a run list from before the
    # run that just happened on top of the fresh one ``session.hello`` carried.
    "jobs.state": JobSurface,
    # The queue's rows, the worker ceiling and how many seats are taken (ADR-202). A state frame
    # like ``jobs.state`` beside it: the bus never buffers it, and a window that connects
    # mid-session gets the queue from ``session.hello`` instead.
    "queue.state": QueueSurface,
    # One sentence announcing that a queue job finished, failed or needs the person. Not a state
    # frame and published with ``replay=False``: it is the popup's ring, not a record — the row
    # and its status are the record, and replaying the ring to a window that opens later alerts
    # someone to news the panel already tells.
    "queue.notice": QueueNotice,
    # The skill list and the rules it is injected under. A state frame like the three above, so
    # the bus never buffers it and a reconnect gets it from ``session.hello`` instead.
    "skills.state": SkillsSurface,
    # A skill the model read out of a conversation, awaiting this person's confirmation. Not a
    # state frame and published with ``replay=False`` on purpose: it is not a record of anything
    # that happened, and replaying it to a window that opens later would ask that window to
    # confirm a conversation it never showed anyone.
    "skills.proposal": SkillProposal,
    "skills.rejected": SkillsRejected,
    # The answer to one window's keyword search. Deliberately *not* in ``server.bus.STATE_TYPES``
    # and published with ``replay=False``: unlike the surface above it is not a record of what this
    # process holds, it is a list of things a stranger's index happened to hold a moment ago.
    "skills.search": SkillsSearch,
    "dream.progress": DreamProgress,
    "dream.report": DreamReport,
    "shell.status": ShellStatus,
    "browser.status": BrowserStatus,
    "mcp.servers": McpSurface,
    "mcp.rejected": McpRejected,
    # The answer to one search of the public MCP registry (ADR-082). Not a state frame and published
    # with ``replay=False``: it reports what a lookup said at one moment, not what this process
    # holds, and a window that connects later should not be shown someone else's search results.
    "mcp.catalog": McpCatalog,
    # What one update click turned out (ADR-088). Not replayed, for the same reason as the search
    # answer above it: it is a receipt for a press, not a state.
    "mcp.update": McpUpdate,
    # The tool list used to travel only inside ``session.hello``, which meant a server added or
    # refused mid-session left the UI holding a list that no longer described the process. It is
    # replayed for the same reason the surfaces above are: a window that reconnects has to be
    # told what the model can call *now*.
    "tools.surface": ToolSurface,
    # The answer to one click on the help button. Neither is a state frame and both are published
    # with ``replay=False``: they report an attempt to open something, not a condition this process
    # holds, and a window that connects later should not be told that a browser opened.
    "help.opened": HelpOpened,
    "help.refused": HelpRefused,
    # The About panel (ADR-071). ``about.state`` is a state frame — the bus never buffers it, and a
    # window that connects gets it in ``hello`` instead — while ``about.report`` reports one click,
    # like the help frames above it.
    "about.state": AboutState,
    "about.report": AboutReport,
    # The Documents panel (ADR-162). ``documents.state`` is a state frame — never buffered, and a
    # connecting window gets it in ``session.hello`` — exactly like the four surfaces above it.
    "documents.state": DocumentsSurface,
    # One root's file rows, answering one request. Not a state frame and never replayed: a page
    # of a table that moves during a walk, and a stale page replayed over a live panel is the
    # stale-delta failure in list form.
    "documents.files": DocumentsFiles,
    # One boundary crossed in a walk. Not a state frame and never replayed — see the payload's
    # own comment about the replay buffer, which is the difference from ``dream.progress`` above
    # (a dream run has a handful of stages; a corpus walk has one frame per file).
    "documents.progress": DocumentsProgress,
    # The corpus map (ADR-170): the answer to one ``documents.map`` ask. Page-shaped and never
    # replayed, the ``documents.files`` reason two rows above — and it is an ask, not a clock,
    # that produces it, so a window that never asked has nothing to be handed on connect.
    "documents.map": DocumentsMap,
    "documents.pick_folder": DocumentsPicked,
    # The picture save (ADR-191): the one answer to one save press over the enlarged view,
    # the cancel included. Never replayed, for the pick frame's reason one row above — a
    # sentence about a dialog this window can no longer see is not a fact a late window has.
    "pictures.save": PictureSaved,
    # The unplanned failure of a command, and the answer to a frame that never parsed. Not a state
    # frame, and published with ``replay=False``: it reports one attempt that went wrong, and a
    # window that connects later has no click of its own to attach it to.
    "command.failed": CommandFailed,
}


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid")

    v: int = PROTOCOL_VERSION
    seq: int
    ts: str
    type: str
    turn_id: str | None = None
    request_id: str | None = None
    payload: dict[str, Any]


class UnknownEventType(ValueError):
    """Raised when code asks the bus to emit an event type we never declared."""


def build_event(
    event_type: str,
    payload: Payload,
    *,
    seq: int,
    turn_id: str | None = None,
    request_id: str | None = None,
) -> Event:
    """Validate a payload against its declared type before it can go on the bus."""
    expected = EVENT_MODELS.get(event_type)
    if expected is None:
        raise UnknownEventType(event_type)
    if not isinstance(payload, expected):
        raise TypeError(f"{event_type} requires {expected.__name__}, got {type(payload).__name__}")
    return Event(
        seq=seq,
        ts=now_iso(),
        type=event_type,
        turn_id=turn_id,
        request_id=request_id,
        payload=payload.model_dump(mode="json", exclude_none=True),
    )


# ---------------------------------------------------------------- incoming commands


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TurnSubmitCommand(Command):
    type: Literal["turn.submit"]
    text: str = Field(min_length=1, max_length=32_000)
    client_turn_id: str | None = None
    #: Ids returned by ``POST /api/attachments``, not paths and not contents. The bytes have already
    #: landed — this says which of them belong to this message.
    #:
    #: The bound is the store's own cap (``MAX_ATTACHMENTS_PER_MESSAGE`` in
    #: ``store/attachments.py``), not a looser wire sanity check sitting above it. A wider number
    #: here is a message the backend half reads: the store keeps the first four and drops the rest
    #: with a log line, so the person named five files, the model saw four, and nothing on screen
    #: said which. Refusing the frame is the version where the answer arrives.
    #:
    #: The number is written in three places — here, the store, and ``MAX_ATTACHMENTS`` in
    #: ``app/src/components/Composer.tsx`` — because a wire model cannot import a store constant
    #: without a cycle. ``tests/test_events.py::test_the_box_that_attaches_stops_where_the_command_
    #: and_the_store_stop`` reads all three and fails if they disagree.
    attachments: tuple[str, ...] = Field(default=(), max_length=4)


class AttachmentUpload(BaseModel):
    """The body of ``POST /api/attachments`` — an HTTP body, not a socket frame.

    Base64 in JSON rather than a multipart form for one plain reason: this backend has no
    ``python-multipart`` dependency, and adding a parser for a second encoding of the same request
    to avoid ~6 MB of JSON is not a trade worth making. The consequence is that the bytes are ~33 %
    larger on the wire than the file, which a loopback socket does not notice.

    What is *not* here is a path. The page reports a file's name and its bytes; where the copy goes
    is decided by ``store/attachments.py``, and nothing in this process ever opens the original
    (ADR-066). ``data`` is bounded to roughly the store's own byte cap so an oversized upload is
    refused by the contract instead of being decoded into memory first; the store's cap is still the
    one that decides, and it is checked on the decoded bytes.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=400)
    data: str = Field(min_length=1, max_length=6_000_000)
    media_type: str = Field(default="", max_length=120)


class TurnCancelCommand(Command):
    type: Literal["turn.cancel"]
    turn_id: str
    reason: Literal["user", "system", "timeout"] = "user"


class ThinkingShowCommand(Command):
    """Ask the backend to start (or stop) streaming the model's own reasoning (ADR-087).

    Off until a window asks, which is what keeps ADR-004's boundary intact by default: a build
    nobody clicked on still never puts a reasoning string on the wire. The flag is one per
    process rather than one per socket, and that is honest because every socket that could see
    the text already holds the per-launch token and the whole transcript (ADR-009) — there is no
    second-class connection to protect from it.

    Deliberately not a setting: a setting is patched by anything that can patch settings, and
    this opens a channel that carries the model's private traces. It travels as a command, the
    same way opening a microphone does.
    """

    type: Literal["thinking.show"]
    shown: bool


class HealthRefreshCommand(Command):
    type: Literal["health.refresh"]


class LlmTestCommand(Command):
    """Probe the inference endpoint now, and answer with what was reached (ADR-076).

    One command rather than a re-use of ``health.refresh`` because the two answer different
    questions: that one asks the health loop to repaint the chip, this one asks "did the endpoint
    in these settings answer, and what did it say". It cannot change anything — there is no field
    here for a URL, a model or a credential, so the probe can only ever describe what this process
    is already configured with, and a panel cannot be pointed at a server the person did not save.
    """

    type: Literal["llm.test"]


class RagTestCommand(Command):
    """Probe the vector database's address now, and answer with what was reached (ADR-196).

    ADR-076's boundary law restated at the second door: one command, no fields. A host, a port,
    a collection or a credential as a field would let a page aim the probe at a database this
    process was never configured to reach — the only address ever dialed is the one in ``[rag]``,
    and the answer frame spells it back so the person can see which address that was.
    """

    type: Literal["rag.test"]


class ConversationNewCommand(Command):
    """Close the conversation this process is writing to and open the next one.

    Nothing is deleted, and the command cannot delete anything: the rows stay exactly where they
    are, the store stops appending to the old conversation, and the closed one becomes what the
    consolidation pass reads when it next runs. That is the whole design of ARCHITECTURE.md §5 —
    the raw log is append-only and derived memory is a separate layer — so a "new conversation"
    button that also destroyed the old one would be the one UI affordance that contradicted it.

    There is deliberately no ``title`` field. Nothing in this build reads ``conversations.title``,
    so an input for it would be a control that changes a value nothing displays.
    """

    type: Literal["conversation.new"]


class HistoryListCommand(Command):
    """Ask for the history panel's paint.

    Paged rather than whole, because the list never shrinks: a year of desktop use is a few hundred
    rows, and a frame carrying every one of them on every open is a frame the panel cannot show.
    ``total`` comes back on the surface so the panel can say how many it has not shown.
    """

    type: Literal["history.list"]
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class HistoryDeleteCommand(Command):
    """Throw one *older* conversation away for good.

    The destructive command on this socket, and the one the append-only log already accounts for:
    every table that points at ``conversations`` carries ``ON DELETE CASCADE`` from the first
    migration, on the reading that SECURITY.md §6's "deleting a conversation is a real delete" is a
    statement about the schema. What goes with it — the messages, the attached-file copies under the
    data dir, and any episode the overnight pass has not consolidated — is reported back on the
    surface rather than left to be discovered.

    The conversation currently being written to is refused by the store, not by this model: the
    panel is a list of older conversations, and deleting the live one would leave a window showing
    rows that no longer exist.

    There is no undo, and the panel asks twice before it sends this (``JobsPanel``'s armed button is
    the pattern), naming how many messages it is about to remove.
    """

    type: Literal["history.delete"]
    conversation_id: str = Field(min_length=1, max_length=64)
    #: The page the panel is looking at, echoed back on the repaint that answers this. A delete
    #: publishes a fresh surface — the list changed — and a person who was on the third page of a
    #: long list should land on the third page with the sentence about what went, not on page one
    #: with it.
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class HistoryExportCommand(Command):
    """Write one conversation out as a markdown file, into a directory this build chose.

    No path on the wire, for the reason ``store/attachments.py`` opens with: a name that arrives
    over a socket is a string, and the filesystem has no parameter binding. The backend builds the
    filename from the conversation's own date and id and reports where it put it.
    """

    type: Literal["history.export"]
    conversation_id: str = Field(min_length=1, max_length=64)
    #: Same reason as on ``HistoryDeleteCommand``: the answer is a fresh surface, and it should be
    #: the page the person was looking at with the sentence about the file, not page one.
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class HistoryLoadCommand(Command):
    """Make an older conversation the one being written to again.

    The other half of :class:`ConversationNewCommand`. That one closes a conversation and opens an
    empty one; this one closes the current one and adopts a stored one, so a person who left a
    discussion three weeks ago can pick it up where it stopped. Nothing is written to the log by
    this command and nothing is deleted: the conversation being left keeps every row, becomes an
    older row in the same list, and can be loaded back. What moves is the store's append target and
    the runtime's in-memory history, which is replaced by the loaded conversation's own rows — the
    next answer has to be told the context it would have had if the window had never left.

    A turn that is running is stopped first, in the order ``conversation.new`` uses and for the
    reason it states: ``_record`` files an exchange under whatever conversation is current when the
    turn *finishes*, so moving the target mid-turn would file the old conversation's answer into the
    loaded one. The store's refusals are checked **before** that stop, because an answer destroyed
    for a load that was then refused is an answer nobody asked to lose.

    ``limit``/``offset`` echo the page the panel is looking at, for the ``history.state`` repaint
    that follows the load: the row just adopted has to stop offering delete and start saying "this
    conversation", on whatever page the person was reading.
    """

    type: Literal["history.load"]
    conversation_id: str = Field(min_length=1, max_length=64)
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class SecurityListCommand(Command):
    """Ask for the security panel's paint (ADR-194).

    Both halves in one answer, because the person's ask is one question — "trace all
    approved grants by the user then all commande that have been executed using this grant" —
    and a panel that painted this page's grants against another page's calls would be
    answering something nobody asked. Paging bounds are copied whole from
    ``HistoryListCommand``: one paging law on this socket, not two, and the panel prints the
    same "500 is the widest window" sentence.

    There is deliberately NO window on the wire. The 30 days the person asked for is a
    setting (``[permissions].journal_days``, read at answer time), not a request field — a
    command that could widen it would let a page decide for itself how much of the machine's
    trail to display, and the setting is where that decision belongs. And per the person's
    fork, the window is a READ bound: nothing this panel hides is deleted, and the rows come
    back into view by moving the setting, not by undo.
    """

    type: Literal["security.list"]
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class SettingsUpdateCommand(Command):
    """A nested patch mirroring the config sections, e.g. ``{"llm": {"max_tokens": 4096}}``.

    The shape matches config.toml on purpose: the same names, the same nesting, so a value
    the user reads in the file is the value the panel edits. Unknown paths, refused paths and
    invalid values are the settings service's business, not this model's — the model's job is to
    know when a message is malformed, not when a request is impossible. A restart-required path
    is neither: it is accepted, staged for the next launch, and answered with a restart offer
    (ADR-051).
    """

    type: Literal["settings.update"]
    patch: dict[str, Any] = Field(min_length=1)


class SettingsRestartCommand(Command):
    """Relaunch this process so what the panel staged takes effect.

    No fields, and deliberately no "restart anyway" flag. The settings service refuses a request
    with nothing staged, which is the only guard a restart needs: without it, a stray click — or a
    page's own script — restarts the app for nothing, and a shell that relaunches a process for
    nothing is one double-click away from a loop. The person has to have changed something first,
    and the paths that are waiting are named back to them before anything happens.
    """

    type: Literal["settings.restart"]


class VoiceStartCommand(Command):
    """Turn the microphone on.

    A command rather than a setting, on purpose: opening a capture device is a privacy-
    relevant action, so it has to be something the user did, not something a configuration
    patch did to them. ``device`` is optional because the machine's own device list is what
    the backend already knows; naming one that is not there fails with the name in it.
    """

    type: Literal["voice.start"]
    device: str | None = None


class VoiceStopCommand(Command):
    """Close the microphone and stop talking. Idempotent — stopping a stopped mic is fine."""

    type: Literal["voice.stop"]


class VoiceInterruptCommand(Command):
    """Stop the sentence being read aloud, and nothing else. Idempotent.

    Added because ``voice.stop`` was the only way to be quiet, and it is a much bigger promise:
    it takes the capture path down with it. A person whose assistant has started reading a long
    answer back to them wants the voice off and the conversation still open — pressing the
    microphone's own control for that would close the microphone they are about to speak into.

    No fields, and deliberately none: there is exactly one sentence being spoken, this process
    knows which one, and a command that took a turn id or a text fragment would be a client
    naming something the backend would then have to guess at.
    """

    type: Literal["voice.interrupt"]


class ApprovalDecideCommand(Command):
    """Answer a pending approval. There is deliberately no ``scope`` field, and no tool name.

    "Allow this once" and "allow for this session" are different promises, and the second one is
    the one added 2026-10-16 because a morning of six shell commands was six identical clicks. It
    still names nothing: the tool it grants is read off the *pending request* this id belongs to,
    so the widest thing a client can ask for is the exact tool the card in front of it was
    showing. It is not a pattern, not a prefix, and not a way to reach a tool that
    ``[permissions].deny`` refuses — that never produces a card to click.

    The calm, permanent way to pre-approve remains an entry in ``[permissions].allow`` — written
    into ``config.toml``, or staged from the tool's row by ``mcp.grant_tool`` (ADR-108), which this
    process reads at the next launch and not at this one. A session grant is forgotten when the
    process exits and is never written to disk; see ``permissions/approvals.py``.
    """

    type: Literal["approval.decide"]
    approval_id: str = Field(min_length=1, max_length=64)
    # The ledger's own vocabulary, imported rather than restated: a command the ledger would
    # refuse and a command the schema accepts must not be two different sets.
    decision: ApprovalDecision


class ApprovalsRevokeCommand(Command):
    """Take one session grant back.

    The name has to be the exact one the panel is showing, because that is the same key the grant
    was stored under: revoking a pattern would be the widening-by-another-name that the whole
    design refuses. Revoking something that is not granted answers with the unchanged surface
    rather than an error — the panel is already showing what is there.
    """

    type: Literal["approvals.revoke"]
    tool: str = Field(min_length=1, max_length=200)


class MemoryRememberCommand(Command):
    """The user telling Maximus something to keep.

    ``origin`` is fixed to ``user`` by the handler rather than taken from the wire: a client
    that could claim "the model said this" about its own input would put the lie in the
    provenance column, which is the one column the whole memory design depends on.

    ``subject`` and ``predicate`` are the optional pair that says *what the note is about*.
    They are what makes contradiction detection possible — the rule is "same subject, same
    predicate, different value" — and a note without them is stored faithfully and never
    compared to anything. Leaving them out is the honest default for a sentence like "I
    prefer terse answers"; filling them in is what lets "I live in Delft" and "I live in
    Rotterdam" meet each other in the explorer instead of both sitting there quietly.
    """

    type: Literal["memory.remember"]
    value: str = Field(min_length=1, max_length=4_000)
    kind: MemoryKind = "fact"
    subject: str = Field(default="", max_length=120)
    predicate: str = Field(default="", max_length=120)


class MemoryCorrectCommand(Command):
    """Rewrite a memory's text. Every changed field is written to the revision history."""

    type: Literal["memory.correct"]
    fact_id: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=4_000)


class MemoryForgetCommand(Command):
    """Delete a memory for real. The value goes; a tombstone stays (SECURITY.md §6)."""

    type: Literal["memory.forget"]
    fact_id: str = Field(min_length=1, max_length=64)


class MemoryResolveCommand(Command):
    """Decide a contradiction.

    ``keep_fact_id`` names the memory that wins, because pointing at a fact is what the
    explorer lets a person do; omitting it means both stand, which is a real answer and not
    a way of avoiding the question.
    """

    type: Literal["memory.resolve"]
    conflict_id: str = Field(min_length=1, max_length=64)
    keep_fact_id: str | None = None
    resolution: str = Field(default="", max_length=500)


class MemoryListCommand(Command):
    """Ask for the explorer's paint. ``query`` empty means browse, not search."""

    type: Literal["memory.list"]
    query: str = Field(default="", max_length=300)


class DreamRunCommand(Command):
    """Ask for a consolidation run now, rather than at the scheduled hour.

    ``dry_run`` defaults to *true*: the request that is safe to make from a UI at any moment
    is the one that changes nothing. Committing proposals is a separate, explicit act —
    accepting them in the journal — so no command on this socket can write a memory the user
    has not looked at.
    """

    type: Literal["dream.run"]
    dry_run: bool = True


class DreamCancelCommand(Command):
    """Stop a running job. Its checkpoint stays, so a later run resumes rather than restarts."""

    type: Literal["dream.cancel"]
    job_id: str = Field(min_length=1, max_length=64)


class DreamDecideCommand(Command):
    """Accept or reject one proposal.

    Accepting writes the memory through the same path as any other — including the
    contradiction rule — with ``origin`` fixed to ``dream``. The wire cannot claim a proposal
    was something the user said, which is the whole point of keeping the two apart.
    """

    type: Literal["dream.decide"]
    proposal_id: str = Field(min_length=1, max_length=64)
    decision: Literal["accept", "reject"]


class DreamListCommand(Command):
    """Ask for the journal's paint."""

    type: Literal["dream.list"]


#: A wall-clock start time for a job: what a date control writes. Deliberately without an
#: offset — the scheduler reads it in the machine's own timezone, which is the only timezone in
#: which "every morning at 09:00" means anything on a desktop assistant.
_LOCAL_CLOCK = r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?$"


def _normalise_clock(value: str) -> str:
    """Validate a job's start time and reduce it to ``YYYY-MM-DDTHH:MM``.

    Parsing rather than pattern-matching alone, because ``2026-02-30 09:00`` matches the shape
    and is not a time. A malformed one never reaches the table: ``parse_command`` returns
    ``None`` for it and the socket ignores the frame, which is what keeps a typo in a newer UI
    from taking the backend down. The panel keeps its last honest paint rather than gaining a
    job that never fires — and a ``start_at`` that got in some other way (a hand-edited
    database) is reported by the scheduler as a broken job, not treated as one with no runs.
    """
    raw = value.strip()
    try:
        parsed = datetime.strptime(raw.replace("T", " "), "%Y-%m-%d %H:%M")
    except ValueError:
        try:
            parsed = datetime.strptime(raw.replace("T", " "), "%Y-%m-%d %H:%M:%S")
        except ValueError as exc:
            msg = f"start_at must be 'YYYY-MM-DDTHH:MM' (local time); got {value!r}"
            raise ValueError(msg) from exc
    return parsed.strftime("%Y-%m-%dT%H:%M")


class JobCreateCommand(Command):
    """Schedule a job: a start time, a frequency and its count, and the prompt or two it runs.

    The two prompts are the brief's own pair. ``base_prompt`` is what runs the first time —
    and every time, when no ``recurring_prompt`` was given — and ``recurring_prompt`` is what
    runs on every occurrence after the first. ``every`` is how many of the chosen unit lie
    between two occurrences, so ``minute`` + ``15`` is a quarter hour and the default ``1`` is
    what a job written before the field existed means. Nothing here can make a job run *now*:
    that is ``job.run``, so creating a job whose start time is ten seconds away does not race a
    button the person has not pressed yet.
    """

    type: Literal["job.create"]
    name: str = Field(min_length=1, max_length=80)
    base_prompt: str = Field(min_length=1, max_length=8_000)
    frequency: JobFrequency
    start_at: str = Field(pattern=_LOCAL_CLOCK)
    recurring_prompt: str = Field(default="", max_length=8_000)
    every: int = Field(default=1, ge=1, le=EVERY_MAX)

    @field_validator("start_at")
    @classmethod
    def _clock(cls, value: str) -> str:
        return _normalise_clock(value)


class JobUpdateCommand(Command):
    """Change one job. Absent fields stay as they are.

    A patch rather than a full rewrite because the panel edits one thing at a time — a job's
    start time, its enabled flag — and a rewrite would let a stale window undo an edit another
    window just made. Editing the prompts does not rewrite the run log: what ran last week ran
    with last week's prompt, and that is the record.
    """

    type: Literal["job.update"]
    job_id: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, min_length=1, max_length=80)
    base_prompt: str | None = Field(default=None, min_length=1, max_length=8_000)
    recurring_prompt: str | None = Field(default=None, max_length=8_000)
    frequency: JobFrequency | None = None
    start_at: str | None = Field(default=None, pattern=_LOCAL_CLOCK)
    enabled: bool | None = None
    every: int | None = Field(default=None, ge=1, le=EVERY_MAX)

    @field_validator("start_at")
    @classmethod
    def _clock(cls, value: str | None) -> str | None:
        return None if value is None else _normalise_clock(value)


class JobDeleteCommand(Command):
    """Stop a job repeating, and drop its run log.

    The only destructive command in this set, and it is the person's own: the run rows belong
    to the job, and keeping the log of a job that no longer exists would be a row nobody can
    read. The conversation the job's turns took part in is untouched — those rows are the raw
    record and live in ``messages``, not here.
    """

    type: Literal["job.delete"]
    job_id: str = Field(min_length=1, max_length=64)


class JobRunCommand(Command):
    """Run one job now, whether or not its scheduled minute has arrived.

    This is how a person checks a job works before trusting a schedule with it, and it is
    answered by the same run-log row a scheduled run writes, with ``requested_by`` saying who
    asked. It cannot create a job, widen what the job may do, or run one that is switched off
    in ``config.toml``.
    """

    type: Literal["job.run"]
    job_id: str = Field(min_length=1, max_length=64)


class JobCancelCommand(Command):
    """Stop a run that is in flight. The run row stays, labelled ``cancelled``."""

    type: Literal["job.cancel"]
    run_id: str = Field(min_length=1, max_length=64)


class JobListCommand(Command):
    """Ask for the panel's paint."""

    type: Literal["job.list"]


class QueueAddCommand(Command):
    """Put one prompt into the conversation queue (ADR-202).

    The person pressed "Send to jobs queue" in the composer: no schedule, no name, one prompt —
    a worker will take it when a seat under ``[jobs].queue_workers`` is free, or the row waits
    ``paused`` until one is. The bound is the scheduled job prompt's bound because this text is
    the whole worker turn: one prompt, and the worker's instructions around it.
    """

    type: Literal["queue.add"]
    prompt: str = Field(min_length=1, max_length=8_000)


class QueueListCommand(Command):
    """Ask for the queue panel's paint."""

    type: Literal["queue.list"]


class QueueCancelCommand(Command):
    """Stop one queue job. The row stays, labelled ``cancelled``.

    This is how a running worker is stopped — the same cancellation a Stop button drives, by
    turn id under the hood — and how a waiting row leaves play. Like ``job.cancel``, the record
    of the attempt survives the stopping.
    """

    type: Literal["queue.cancel"]
    queue_id: str = Field(min_length=1, max_length=64)


class QueueRemoveCommand(Command):
    """Drop a queue row, and the worker conversation it filed, together (ADR-202).

    The person's own "reverse in case of problem" control. §6's delete law applies whole: a row
    that names a conversation takes that conversation with it, and the engine refuses rather
    than leaving an exchange no row points at — an orphaned transcript is the thing the security
    tab exists to make accountable.
    """

    type: Literal["queue.remove"]
    queue_id: str = Field(min_length=1, max_length=64)


class SkillCreateCommand(Command):
    """Write a skill to its own file: a name, and the prompt it contributes to future turns.

    This is the "type the prompt directly" path — the person's own words, no model in between.
    It is also what confirming a proposal turns into: the panel sends the proposal's text back
    through this command, edited if the person edited it, which is why there is no
    ``skill.accept`` and no pending state on the server. What arrives on the wire is the thing
    that gets saved, so what the person saw in the confirmation step is what they are agreeing to.
    """

    type: Literal["skill.create"]
    name: str = Field(min_length=1, max_length=SKILL_NAME_MAX)
    prompt: str = Field(min_length=1)
    summary: str = Field(default="", max_length=SKILL_SUMMARY_MAX)
    source: SkillSource = "manual"
    conversation_id: str = Field(default="", max_length=64)


class SkillUpdateCommand(Command):
    """Change one skill. Absent fields stay as they are.

    A patch rather than a rewrite because the panel edits one thing at a time — the activate
    switch, one prompt — and a rewrite would let a stale window undo an edit another window just
    made. ``enabled`` is the activate/deactivate control: it changes what the *next* turn is told,
    and nothing about a turn already in flight.
    """

    type: Literal["skill.update"]
    skill_id: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, min_length=1, max_length=SKILL_NAME_MAX)
    prompt: str | None = Field(default=None, min_length=1)
    summary: str | None = Field(default=None, max_length=SKILL_SUMMARY_MAX)
    enabled: bool | None = None


class SkillDeleteCommand(Command):
    """Remove a skill, which means deleting its file.

    The only destructive command in this set, and the person's own: the file is the record, so
    there is no "deactivate instead" trap hidden in here — the panel asks twice before it sends
    this, and says which file it is about to remove.
    """

    type: Literal["skill.delete"]
    skill_id: str = Field(min_length=1, max_length=64)


class SkillDistilCommand(Command):
    """Ask the model what skill this conversation suggests — and get a proposal, not a skill.

    There is no conversation id on this frame on purpose: the conversation to read is the one
    this process is holding, which is the only conversation the person in front of the panel
    means. The call goes through the same single inference slot as a typed turn and is refused
    while a turn is in flight rather than queued, and what it writes is nothing at all — the
    answer comes back as ``skills.proposal`` for the person to confirm or throw away.

    ``note`` is an optional steer in the person's own words ("focus on how the test was
    isolated"). It is the only part of this frame that reaches the model besides the transcript.
    """

    type: Literal["skill.distil"]
    note: str = Field(default="", max_length=500)


class SkillListCommand(Command):
    """Ask for the panel's paint."""

    type: Literal["skill.list"]


class SkillSearchCommand(Command):
    """Look for skills other people published, by keyword (ADR-093).

    A search changes nothing and asks for nothing: it does not stage a download, and no result on
    the list is a skill this machine has. What it does need is a network call, so it is answered
    off the socket handler like ``skill.distil`` is, and a refusal comes back as a ``skills.search``
    with a ``note`` rather than as silence — "the search tool is not on this machine" is a sentence
    the person can act on, and an empty list is not.

    ``owner`` narrows the search to one publisher. It is here because the index offers it and
    because "show me only what this person publishes" is the one filter that changes what someone
    decides to install.
    """

    type: Literal["skill.search"]
    query: str = Field(min_length=1, max_length=120)
    owner: str = Field(default="", max_length=60)


class SkillInstallCommand(Command):
    """Fetch one named skill from one named repository, and hold it as a proposal.

    The two fields are the pair the search returned, unchanged. They are bounded here and checked
    again at the fetch, because they become the arguments of a command line: this build spawns the
    fetcher without a shell, so there is no string to break out of, and what is left to guard is
    the argument boundary — which is why a value that begins with a dash, or carries whitespace or
    a control character, is refused before anything is spawned.

    Nothing about this command is a yes to running the result. What lands is a skill switched
    **off**, whose full text the panel shows, and the person activates it by name. Third-party
    instructions do not become standing instructions by being downloaded.
    """

    type: Literal["skill.install"]
    source: str = Field(min_length=1, max_length=SKILL_ORIGIN_MAX)
    skill: str = Field(min_length=1, max_length=SKILL_UPSTREAM_MAX)


class SkillUpdateSourceCommand(Command):
    """Re-fetch a downloaded skill from the repository it came from.

    Named ``update_source`` rather than ``update`` because it is a different act from
    ``skill.update``: that one changes the person's own text, this one replaces it with somebody
    else's newer text. The two must not be the same command, and the two must not have the same
    effect on whether the skill is in effect — an update that changed the text switches the skill
    off and says why, because the text the person read is no longer the text on disk.

    If the upstream file is byte-for-byte what this machine already installed, nothing is written
    and the panel is told so.
    """

    type: Literal["skill.update_source"]
    skill_id: str = Field(min_length=1, max_length=64)


#: How much one server definition may carry. Every other field on this command is bounded, and
#: these two were the exception: an argument list and an environment of any size arrive on a
#: socket, get written to the owned-servers file, and end up on a subprocess command line, where
#: the operating system — not this application — decides when it is too much. Bounding them here
#: is what makes the answer a ``mcp.rejected`` naming the field rather than a failure three layers
#: down. The counts are generous by construction: no server this project ships or has measured
#: comes near them, so the bound only ever catches a mistake, never a real definition.
MCP_ARGS_MAX = 64
MCP_ENV_MAX = 64
MCP_HEADERS_MAX = 16
_McpArg = Annotated[str, StringConstraints(min_length=1, max_length=500)]
_McpEnvKey = Annotated[str, StringConstraints(min_length=1, max_length=120)]
_McpEnvValue = Annotated[str, StringConstraints(max_length=2_000)]
# The header name is constrained by pattern here rather than left to ``discovery.headers_problem``,
# because a header name with a colon or a space in it is not a header — and unlike the url, its
# *shape* is the whole rule, so there is no later sentence worth deferring to.
_McpHeaderKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9-]{0,63}$")]
_McpHeaderValue = Annotated[str, StringConstraints(min_length=1, max_length=2_000)]


class McpAddCommand(Command):
    """Define a tool server Maximus owns, in Maximus's own file (ADR-036).

    This is the one place a new MCP server can be added, and it is a *human* command: nothing
    the model can call reaches it, because the model is offered tools, not the socket. What it
    cannot do is reach anyone else's configuration either — ``~/.claude.json`` and ``.mcp.json``
    stay read-only, which is the rule ``mcp/discovery.py`` has carried since ADR-022.

    A definition whose package version floats is refused by the same pin rule that refuses a
    discovered one, and the refusal comes back on the wire with the reason in it. Adding a
    server is not a way around the policy: the server's tools still have to be classified to be
    offered at all, and an unclassified tool is never offered.

    **Since ADR-133 this command can also name an address**, and that is the one command in this
    file that decides where this machine sends a request. Two things still hold it in: it is a human
    command — the model is offered tools, never this socket — and the endpoint is checked by
    ``discovery.url_problem`` before the store writes it and again before the hub dials it, so a
    cleartext url to a remote host or a credential inside a url is refused twice rather than once.
    What has no answer here is the pin: a url has no version, so the tool list behind it is whatever
    that server decides next, and the guard against that is classification, not this command.
    """

    type: Literal["mcp.add"]
    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    #: Which of the two forms this is. The default is what a page written before ADR-133 sends, so
    #: an older client keeps adding local servers and never sees the new field.
    transport: Literal["stdio", "streamable-http"] = "stdio"
    #: Required for a local server, refused on a remote one — see the validator below.
    command: str = Field(default="", max_length=500)
    args: tuple[_McpArg, ...] = Field(default=(), max_length=MCP_ARGS_MAX)
    env: dict[_McpEnvKey, _McpEnvValue] = Field(default_factory=dict, max_length=MCP_ENV_MAX)
    #: The endpoint, for a remote server. Only the length is checked here; what the url *means* is
    #: refused by ``discovery.url_problem``, so the sentence a person reads is the one the store and
    #: the hub give for the same hand-written file.
    url: str = Field(default="", max_length=URL_MAX_LENGTH)
    #: Request headers, for a remote server: where a bearer token goes. They travel in on this
    #: command and are written to the definitions file; nothing sends them back out — the row
    #: carries ``header_keys`` and no more, as ``env_keys`` has always done.
    headers: dict[_McpHeaderKey, _McpHeaderValue] = Field(
        default_factory=dict, max_length=MCP_HEADERS_MAX
    )
    note: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def _each_transport_carries_its_own_definition(self) -> McpAddCommand:
        """A remote add has a url and no command; a local add the other way round.

        Refusing the mix rather than ignoring the extra half is the same reasoning as
        ``extra="forbid"`` on the stored entry: a definition that carries a command this build will
        never run is a mystery for whoever reads the file next.
        """
        if self.transport == "streamable-http":
            if not self.url:
                raise ValueError("a streamable-http server needs a url to dial")
            if self.command or self.args or self.env:
                raise ValueError(
                    "a streamable-http server is connected to, not started — it has no command, "
                    "arguments or environment"
                )
        elif not self.command:
            raise ValueError("a local server needs a command")
        return self


class McpInstallBundleCommand(Command):
    """Install an MCP Bundle (``.mcpb``) — a search hit's download, or a file the person chose
    (ADR-154).

    A *human* command on the same footing as ``mcp.add``: the model is offered tools, never this
    socket, and the trust statement of the whole feature is that a person pressed a button. What
    the command cannot do is skip the rules the button's result still has to pass: the unpacker
    (``mcp/bundles.py``) refuses the manifest, the archive members and the runtimes it cannot act
    on — each with a sentence — and the landed row goes through the store's own name and pin
    rules and then the classification wall like any other. A signed bundle is reported as
    *signed, not verified*: the format has no trust root.

    Exactly one of ``path``/``url`` names the source. The ``url`` is one a search result carried;
    its download is https-only end to end, size-capped while streaming, and hash-checked against
    ``sha256`` when the registry named one. ``config`` answers the bundle's declared
    ``user_config`` keys; a required key with no value and no default is a refusal, never a guess.
    """

    type: Literal["mcp.install_bundle"]
    #: A local ``.mcpb`` the person chose in the panel's file picker.
    path: str = Field(default="", max_length=500)
    #: A search hit's download location. Only ever filled from a catalog hit this build rendered.
    url: str = Field(default="", max_length=URL_MAX_LENGTH)
    #: The hash the registry published for that url, carried along so the download can be checked
    #: before a byte of it is unpacked.
    sha256: str = Field(default="", max_length=64)
    #: Values for the bundle's declared ``user_config`` keys, by key name.
    config: dict[_McpEnvKey, _McpEnvValue] = Field(default_factory=dict, max_length=MCP_ENV_MAX)

    @model_validator(mode="after")
    def _one_source(self) -> McpInstallBundleCommand:
        if bool(self.path) == bool(self.url):
            raise ValueError(
                "an install names one source — the file you chose or a search hit's url, not "
                "both and not neither"
            )
        return self


class McpRemoveCommand(Command):
    """Delete a Maximus-owned server definition. It cannot remove a discovered one."""

    type: Literal["mcp.remove"]
    name: str = Field(min_length=1, max_length=64)


class McpSetEnabledCommand(Command):
    """Stop or allow one server, by name. Every declared server takes this, not only one this
    build wrote.

    Two kinds of row, and the difference is in where the decision is written rather than in
    whether it is made. A definition this build owns carries its own ``enabled`` flag, so the
    flag is what changes. A server read out of another tool's configuration is switched by
    recording its name in this app's own file as one it refuses to start — the declaring file is
    read and never written, because a tool that edits the configuration which grants reach is a
    privilege escalation with a friendly name (ADR-022).

    Both directions are attempted live, and the panel is told which one actually happened.
    Turning a server off closes it now. Turning one on starts it now when this process still
    holds the command line it last ran it from, and says so when it does not — a server this
    build cannot name is a server that waits for the tool servers to start again, and the notice
    under the list has to say that rather than claim it is up.
    """

    type: Literal["mcp.set_enabled"]
    name: str = Field(min_length=1, max_length=64)
    enabled: bool


class McpSetLimitsCommand(Command):
    """Say how often one server may be called, and mean it from now on (ADR-091).

    Two numbers, because a server that answers can still be a server that is being asked too
    often: the shipped search entry reaches a search engine through a headless browser, and the
    answer to being asked too fast is a bot check rather than an error this build could handle. A
    refusal from the far end is not negotiable, so the throttle sits on this side of the wire.

    ``0`` on either box means *off*, and that is the shipped state of every row: a cap of ``1`` by
    default would slow a server on the strength of a guess about what its far end minds. The cap
    bounds calls in flight at the same moment; the spacing is a floor between the moments two calls
    are allowed to *start*, which is the quantity the far end counts (requests per minute) and the
    one that stays honest when the calls themselves take very different times.

    It is a command rather than a settings field because it belongs to a row, not to the build: a
    search server and a desktop server are not the same neighbour, and one number for all of them
    would be wrong in both directions. It takes effect on the running hub immediately — no restart,
    no relaunch — because a gate is a number and a queue, not a subprocess.

    Only a definition this build wrote can be limited. A server found in another tool's
    configuration is refused, for the standing reason (ADR-022): its definition lives in a file
    this build reads and never writes, and a number written next to someone else's grant of reach
    is still a write to that file's meaning.
    """

    type: Literal["mcp.set_limits"]
    name: str = Field(min_length=1, max_length=64)
    #: Calls allowed at the same moment. ``0`` is no cap.
    max_concurrent: int = Field(default=0, ge=0, le=MAX_CONCURRENT_MAX)
    #: Milliseconds between the moments two calls may start. ``0`` is no spacing.
    min_gap_ms: int = Field(default=0, ge=0, le=MIN_GAP_MS_MAX)


class McpSetDismissedCommand(Command):
    """Take a row this build assembled itself out of the panel, or put it back (ADR-081).

    One row has no definition to delete. The browser server's command line is assembled at
    startup from a runtime and a browser found on disk (ADR-035), so ``mcp.remove`` refuses it:
    there is no entry in this app's own file to delete, and reporting a deletion that never
    happened would be a lie about a file. What *is* available is the decision behind the row —
    that this build should stop assembling that command line and stop listing it — and this
    command records exactly that, with ``dismissed: false`` recording the opposite.

    It is not a way to hide a server someone else defined, and not a way to delete one this app
    owns. The name is checked against the rows the panel is showing before anything is written,
    and a row that has a definition of its own is sent back to ``mcp.remove``, which deletes the
    definition rather than dismissing the row. A dismissal is reversible from the panel, which is
    why the surface goes on naming what was dismissed even while listing nothing for it.
    """

    type: Literal["mcp.set_dismissed"]
    name: str = Field(min_length=1, max_length=64)
    dismissed: bool


class McpSetToolEnabledCommand(Command):
    """Allow or disallow one advertised tool, by server and name (ADR-068).

    One tool, one switch, and the decision is a name in this app's own file — the same shape as
    ``mcp.set_enabled`` for a server whose definition someone else wrote. It only ever *narrows*
    what the model is offered: a tool this command turns on is a tool the server already
    advertised to a server this build already connected to and already classified, and a tool that
    failed the classification table, the code-execution rule or its schema stays unoffered with
    the reason printed beside its switch.

    ``tool`` is the name the server advertises, not the qualified ``<server>_<name>`` the model
    sees: a qualified name cannot be split back apart, because server names may contain
    underscores.
    """

    type: Literal["mcp.set_tool_enabled"]
    server: str = Field(min_length=1, max_length=64)
    tool: str = Field(min_length=1, max_length=128)
    enabled: bool


class McpGrantToolCommand(Command):
    """Stage the two configuration entries that let one code-execution tool be offered (ADR-108).

    The ask behind it, from a person looking at the tools panel: *"i don't want to have to modify
    files to give permission. add an allow button so all can be managed from the ui"*. The panel had
    been printing a sentence that named two configuration keys and no way to write them from the
    window, next to a button that read **allow** and did not grant anything.

    **What it writes, and where.** Two entries, through ``SettingsService.update`` and nowhere else:
    ``[mcp].register_tools`` gains the qualified ``<server>:<tool>`` — the spelling
    ``mcp/registry.py`` accepts, and the only one that says *which* server's ``run_command`` a name
    means — and ``[permissions].allow`` gains ``<server>_<tool>``, the exact ``ToolSpec.name`` the
    policy matches. Both keys are in ``RESTART_FIELDS``, so the patch is **staged**: it is
    validated, written to this app's own ``settings.json``, and deliberately kept out of this
    process's configuration. The next launch folds it in before anything is built.

    **What this does not reverse.** The rule ``settings.py`` and ``permissions/policy.py`` both
    state — that the permission table is never widened *at runtime* — is exactly what this command
    honours: it cannot make a tool available in the session that clicks it, and the row says so.
    What changed
    is the narrower claim that no UI can stage one. A running process still cannot widen its own
    policy; a person can queue a widening for the next process, from a button, and see it waiting.

    **Why the click is not the grant.** A restart is a separate command, and the panel offers it
    separately. One click therefore changes a file; the second changes what runs. That gap is the
    point, not an oversight — it is the same two-step ``settings.py`` already uses for
    ``dream.enabled``, ``shell.enabled`` and ``delegation.enabled``, and it is why this command
    answers ``applied: "restart"`` rather than ``"live"``.

    ``tool`` is the name the server advertises, as in ``mcp.set_tool_enabled``, and for the same
    reason: a qualified name cannot be split back apart, because server names may contain
    underscores. The name is checked against the rows the panel is showing before anything is
    written, so a typo is refused to the person's face rather than filed in a list where it would
    match nothing and read, for years, like a decision.
    """

    type: Literal["mcp.grant_tool"]
    server: str = Field(min_length=1, max_length=64)
    tool: str = Field(min_length=1, max_length=128)
    #: True stages both entries; False takes both back out.
    granted: bool


class McpSetClassifyCommand(Command):
    """Write one tool's effect tier into ``[mcp].classify``, or take that line back out (ADR-157).

    The ask behind it, from a person whose installed bundle sat at *offers 0 tool(s) (91 refused)*
    while the panel printed *"add it to [mcp].classify … if you know what it does"* next to buttons
    that wrote other files: *"i want that these buttons to control what's in the mcp.classify table
    (otherwise we have a redundancy)"*. The wall had no door.

    **A tier, not a switch.** ``[mcp].classify`` answers what a tool *does* — and the tier, not a
    yes/no, decides each call (``permissions/policy.py``): read-only and reversible-write run
    card-free, destructive asks every time, code-execution and unclassified deny. A boolean allow
    would have to silently pick one tier for every tool it was clicked on, and writing ``read-only``
    for a mail-deleting tool is a false statement that also removes the approval card. So the panel
    asks the person which tier they assert, and this command writes that answer.

    **Staged, never live.** ``mcp.classify`` is in ``RESTART_FIELDS``: the patch is validated and
    written to this app's own ``settings.json``, and kept out of this process's configuration — the
    tool stays refused in this session and the row says so, because a page's own script must not
    widen the table that decides what its process may do. The next launch folds it in before the
    registry is built.

    **Qualified spelling only.** The key is ``<server>:<tool>``, the form ``mcp/registry.py``
    accepts, never the bare tool name: one bare line would classify every server that ever
    advertises ``task_list``, which is the redundancy this command is meant to end, not spread.
    *Unset* (``effect = null``) removes the line; the tool falls back to the shipped table, or to
    refused — the fail-closed floor this design is built on.
    """

    type: Literal["mcp.set_classify"]
    server: str = Field(min_length=1, max_length=64)
    #: The name the server advertises, as in ``mcp.set_tool_enabled`` and ``mcp.grant_tool``.
    tool: str = Field(min_length=1, max_length=128)
    #: The tier to write, or None to take this app's own line back out.
    effect: ToolEffect | None


class McpSetHeadCommand(Command):
    """Allow one server, or refuse it, while the person is watching (ADR-092, ADR-110).

    The head/headless chip answers one question about the whole machine: do the things this
    assistant does happen in front of me? Until now it changed only what the model was *told*
    about visibility, and every tool stayed reachable either way. This is the other half. With the
    chip on ``head``, a server whose "Head" switch is off is not offered to the model at all, and
    a call that names it anyway is refused with that sentence rather than with "unknown tool" —
    the same distinction ADR-068 drew for a tool switched off by hand.

    One row, by name, and the decision is a name in this app's own file: the same shape as
    ``mcp.set_enabled`` and ``mcp.set_tool_enabled``, and for the same reason — a server declared in
    another tool's configuration has no definition here, and the decision to let it run while you
    watch is still this build's to make. It is a command rather than a settings field because it
    belongs to a row: the chip is already the setting, and a second setting listing every server
    would be a second authority over one list.

    Every row answers, since ADR-110 put the switch on the watched surfaces as well. What those
    rows keep is the default rather than an immunity: the browser row this build assembled itself,
    and any server advertising ``ControlStatus``, start allowed, because they are the surfaces
    ``head`` is about — and switching one off is the person refusing to let the assistant drive the
    window they are looking at, which is a decision they can now make. The terminal, PowerShell and
    the built-in tools are not rows at all — they are this process's own tools, and they work in
    both modes.

    Live in both directions. Off takes that server's tools out of the offer now. On puts back the
    tools this build already classified when the server advertised them, which is why it cannot
    introduce a server, a command line or a name nobody classified — the reach ADR-051 keeps fixed
    at startup stays fixed.
    """

    type: Literal["mcp.set_head"]
    name: str = Field(min_length=1, max_length=64)
    allowed: bool


class McpUpdateCommand(Command):
    """Ask whether one row's package has a newer release, and take it if it does (ADR-088).

    One field, and it is a row's name rather than a version or an address. The version comes from
    the package index that owns the package — ``PYPI_ORIGIN``/``NPM_ORIGIN`` in ``mcp/releases.py``
    are constants for the same reason ``REGISTRY_ORIGIN`` is one: every other outbound address in
    this build belongs to a subsystem the operator configured, and a button that could be pointed
    anywhere would be the first user-dialled outbound connection in a program whose loopback guard
    is inbound only.

    What it may change is one argument of one command line, and only for a row this build owns: the
    version tag on the package the runner fetches. The pin rule is not skipped on the way — the new
    tag goes back through the same ``OwnServer.pin_problem`` a hand-typed definition meets, so an
    index that answers ``latest`` is refused rather than written. A row found in another tool's
    configuration is refused outright, because editing the command line that grants reach in a file
    this build does not own is the escalation ADR-022 was written against.

    The browser row is the one row with no definition to rewrite, and it is the one case where
    "take it" means installing something: the packages are staged into this build's own ``tools/``
    directory, so updating that row runs a package installer inside the application's own files.
    That is why it is a click rather than a background check, why the installer is told to skip
    lifecycle scripts, and why the answer names the versions that went in. Where it runs is stated
    rather than assumed: in a development checkout the tree is the checkout's own ``node_modules``,
    and in a staged bundle the click refuses — a bundle carries ``node.exe`` and no npm, and no
    manifest beside the staged ``node_modules``, which is the other half of why a bundle is updated
    by rebuilding it (measured 2026-10-24).
    """

    type: Literal["mcp.update"]
    name: str = Field(min_length=1, max_length=64)


class McpSearchCommand(Command):
    """Ask the public MCP registry for servers that match a term (ADR-082).

    One field, and the address is not it. ``REGISTRY_ORIGIN`` in ``mcp/catalog.py`` is a constant,
    because every other outbound address in this build belongs to a subsystem the operator
    configured — the inference engine, the speech engines — and a search box that could be pointed
    anywhere would be the first user-dialled outbound connection in a program whose loopback guard
    is inbound only. What is fetched is metadata over HTTPS from one host, with redirects refused
    rather than followed, and the registry hosts no artifacts: a hit names a package, it does not
    carry one.

    It is a command rather than something the page fetches itself because the webview is granted no
    Tauri capabilities at all and its CSP allows no such origin
    (``app/src-tauri/capabilities/default.json``) — the same reason ``help.open`` exists.

    Nothing is installed by this. The answer is a draft for the existing add form, and the write
    still goes through ``mcp.add``, with its pin rule, its name rule and its reserved-name rule
    intact. A server added this way is a server whose tools are unclassified, and an unclassified
    tool is not offered.
    """

    type: Literal["mcp.search"]
    #: The registry's own ``search`` parameter, which is measured to be an AND over terms. The
    #: ceiling is here rather than only in the client so that a long paste cannot turn into a long
    #: query against someone else's service.
    query: str = Field(min_length=1, max_length=200)


class McpListCommand(Command):
    """Ask for the server panel's paint."""

    type: Literal["mcp.list"]


class HelpOpenCommand(Command):
    """Ask for the help to be opened in the person's own browser.

    No fields, and that is the whole design. The alternative — a command carrying a URL — would put
    this process in the business of opening whatever address a client names, on a socket that any
    loopback process with a token can reach. What is opened is decided here, from a directory this
    build ships with, and the only thing the client gets to decide is *whether*.

    It is a command rather than a setting because the webview is granted no Tauri capabilities at
    all (``app/src-tauri/capabilities/default.json``) and the page cannot open a browser by itself;
    the process that owns the machine can, and it is the one place the address can be trusted.
    """

    type: Literal["help.open"]


class AboutRefreshCommand(Command):
    """Ask for the About panel's paint, re-read from this build's files now.

    No fields, and the panel is the whole reason it exists: the licence report is a generated
    file, so a window left open across a rebuild is holding a list from before it. Re-reading
    four manifests and one markdown file is cheap enough to do on a click and not on a timer.
    """

    type: Literal["about.refresh"]


class DocumentsListCommand(Command):
    """Ask for the Documents panel's paint — the surface, and optionally one root's file rows.

    The file list is asked for, not carried: it is a 500-row page of a table that moves during a
    walk, and unlike the memory/jobs/skills surfaces the socket cannot know which root the person
    is about to look at. ``root`` empty means "surface only" — the chip's open, before any
    directory is picked. (ADR-162)

    ``query`` (ADR-167) is the folder-agnostic search: when it is non-empty the answer is the
    page of **every root's** rows whose path contains it — one corpus, one collection (ADR-160),
    so the search has no folder to be scoped to — and the per-root ``root`` half is ignored. The
    needle is matched on the stored path with SQL wildcards escaped, and the page carries its
    ``query`` back so the heading can state, in the frame's own words, what it is a page of.
    """

    type: Literal["documents.list"]
    root: str = Field(default="", max_length=4096)
    query: str = Field(default="", max_length=512)


class DocumentsAddSourceCommand(Command):
    """Stand a directory up as a corpus root.

    The path is the person's own sentence about their machine, and the panel is the first place
    in this build where they can type one; the directory checks (is it one, can it be opened) are
    the backend's to answer with sentences, not exceptions — ADR-161's corpus law travels with the
    command: adding a root is intent, and no file under it is created, moved, renamed or rewritten
    by anything this does. (ADR-162)
    """

    type: Literal["documents.add_source"]
    root: str = Field(min_length=1, max_length=4096)


class DocumentsRemoveSourceCommand(Command):
    """Withdraw a root: the standing intent goes, the file rows cascade with it, and the
    root's vectors are deleted from the collection — the one deletion this panel is allowed to
    make, and only ever of *derived* data. The person's own correction, quoted in ADR-161's row,
    is what pins this sentence: the throwaway is the collection, never the files. Nothing under
    ``root`` is touched, and the refusal/cascade numbers come back on the surface.

    Armed twice before sending, like ``history.delete`` — the vectors are the expensive thing
    to lose. (ADR-162)
    """

    type: Literal["documents.remove_source"]
    root: str = Field(min_length=1, max_length=4096)


class DocumentsIndexCommand(Command):
    """Walk one root: read what changed, embed, write. One walk at a time.

    A second request while one runs is refused with a sentence naming the root that is walking
    (ADR-162), and the run answers progress frames on its own rather than an acknowledgement —
    the measured cost is minutes to tens of minutes, which is the whole reason this is a
    command that spawns rather than one that answers.
    """

    type: Literal["documents.index"]
    root: str = Field(min_length=1, max_length=4096)


class DocumentsStopCommand(Command):
    """Ask the running walk to stop at the next file boundary.

    Cooperative by construction, and the panel says so: a file already inside the guarded
    extractor runs to its own 120 s wall first, because that wall is what ADR-161 measured on a
    real 27 MB PDF and killing the parse would strand the guard's child process. ``root`` empty
    means "whatever is running". (ADR-162)
    """

    type: Literal["documents.stop"]
    root: str = Field(default="", max_length=4096)


class DocumentsWalkAllCommand(Command):
    """Walk every declared folder, in one press (ADR-166).

    The night clock's fire in the person's own hands: each declared root goes through the
    same ``index`` walk the row button makes, in the panel's own order — single-flight rule,
    preflight sentences and corpus law identical. There is **no root on the wire**: the
    folders to walk are the ones the person already declared in the panel, so the press can
    never name a path nobody added. A Stop ends the whole sequence, not just the current
    folder; the walk answers ``documents.progress`` frames exactly like a per-root press.
    """

    type: Literal["documents.walk_all"]


class DocumentsUpdateFileCommand(Command):
    """Re-walk ONE file the panel is already showing (ADR-167).

    Keyed on the store's ``path`` — the row's own key — not on a path typed into a box: an
    update can only name a file this index already has a verdict on, so the press can never
    point the walk at something nobody declared, the same answer to the corpus law 166's
    no-root ``walk_all`` gives. It goes through the very same per-file machinery a folder
    walk calls — digest first, delete-before-upsert, the incremental rule: a file whose
    bytes did not change costs one hash and answers ``unchanged 1`` in the closing frame,
    and a ``failed`` row retries, because 161's ``unchanged()`` refuses to honour a digest
    match on a failed verdict. One walk at a time, so a press while any walk runs meets the
    single-flight sentence. It writes no ``doc_runs`` row (165's rule: the ledger's writer
    is the clock) and it never touches the file on disk.
    """

    type: Literal["documents.update_file"]
    path: str = Field(min_length=1, max_length=4096)
    #: The page this press was made from (ADR-167): the fresh page that rides back is that
    #: same page — a file acted on from a search repaints the search, not the folder's list.
    #: "" means the folder's own page. It is context for the answer, never a path or a scope.
    query: str = Field(default="", max_length=512)


class DocumentsRemoveFileCommand(Command):
    """Forget ONE file's row and delete ITS vectors — the file itself stays (ADR-167).

    The per-file sibling of ``documents.remove_source``, and it inherits that command's whole
    law: the one deletion this panel may make is of *derived* data — points filtered by
    payload ``path``, then the store row, in that order, and a half that fails says which
    half went. Armed twice in the panel before sending, like the source remove, because the
    vectors are the expensive thing to lose — and like every delete in this panel, the
    armed label prints the corpus law: the file on disk is never in reach.
    """

    type: Literal["documents.remove_file"]
    path: str = Field(min_length=1, max_length=4096)
    #: Same page-context echo as the update command (ADR-167): a remove pressed from a search
    #: page rides back the fresh search page, so the person's list does not jump to the file's
    #: folder under their hands.
    query: str = Field(default="", max_length=512)


class DocumentsMapCommand(Command):
    """Ask for the corpus map — geometry for the whole declared corpus (ADR-170).

    NO path, NO root on the wire: the corpus to plot is the corpus already declared in the
    panel, which is 166's rootless ``walk_all`` answering the corpus law again — a press can
    never name a scope nobody added. ``max_nodes`` is a display cap, never a filter over what
    exists: the frame answers ``truncated`` when the cap bites, because "a page, called the
    whole map" is the lie the store's paging idiom exists to prevent. The answer is a
    ``documents.map`` frame, not a reply to this message: the panel asks, the frame arrives,
    exactly the posture of ``documents.list``.

    ADR-174 widened the ask twice, and both wideners stay presses of ONE read: ``query``
    carries the person's own keywords, embedded sidecar-side by the SAME nomic query path
    the model's documents tool uses (never the chat model — the feasibility the person
    asked about was "not use the model", and fastembed's CPU ONNX is what answers), and
    ranking happens against the map's own per-file vectors — the ball, the link and the
    rank are one space. It is keywords, and keywords past ``max_length`` are a pasted
    document, which goes through the indexer, not a search box (``rag/search.py``'s
    ``MAX_QUERY_CHARS`` law, restated here at the door). ``layout`` chooses the
    projection; the FRAME echoes which layout actually drew, because a tiny cloud falls
    back to PCA and the panel must be able to say so rather than claim the asked name.
    ADR-180 made ``galaxies`` the fourth name AND this field's default — the person's
    map ask, verbatim step 5 ("Position communities as galaxy clusters"), is now what
    opening the drawer asks without anyone choosing it; every echo law above rides it
    unchanged, so a build without the umap extra answers the refusal sentence naming
    ``'galaxies'``, and a cloud too small to cluster answers ``"pca"`` out loud.
    """

    type: Literal["documents.map"]
    #: The honest cap is stated in the answer rather than discovered by squinting at it.
    #: ADR-181 moved the DEFAULT 200 -> 1000 because the person asked, verbatim: "i want
    #: he default cap value to be raised from 200 to 1000" — this is their number, typed
    #: into the row, not a machine's; the ``le=2000`` ceiling and its refusal at the door
    #: are untouched, and so is the ``truncated`` sentence that admits a cut.
    max_nodes: int = Field(default=1000, ge=1, le=2000)
    #: Keywords to rank the corpus by (ADR-174). ``""`` means no search — the unfiltered
    #: map, which is what opening the drawer always asked, so forgetting the box is a
    #: non-event on this wire: the next plain ask simply asks it again.
    query: str = Field(default="", max_length=400)
    #: The person's own cosine floor (ADR-178): while a search ranks the corpus, plot only
    #: files at or above this cosine to their words. ``None`` — the default, and what a
    #: box left empty sends — means NO floor: the machine picks no cutoff. ADR-181 moved
    #: the PANEL box's opening draft to the 0.55 the person asked for, and deliberately
    #: moved this door NOT at all: a door default of 0.55 would make even an emptied box
    #: receive a floor, and 178's empty-box-is-no-floor exit — pinned live by the probes'
    #: ``data-floor=""`` lifts — would die wearing a pre-filled number. The default lives
    #: in the box, the door keeps the shrug. That is 174's
    #: law KEPT, not widened — the measured on/off bands still refuse a floor WE chose,
    #: and the only floor this field knows is one THEY typed. ``ge=-1, le=1`` is 172's
    #: theorem stated at the door the person types through: a cosine may not name a
    #: number outside its own domain. The floor applies only while a ranking ran — a
    #: floor without keywords has no cosine to stand against — and the frame echoes
    #: ``None`` when it did not, so no surface can claim a cut that never happened.
    min_cosine: float | None = Field(default=None, ge=-1.0, le=1.0)
    #: Which projection to compute. PCA needs no extra; t-SNE and UMAP arrive through
    #: ``map.py``'s lazy import doors and a build without them answers a refusal SENTENCE
    #: naming the extra — never a silently different picture. ``galaxies`` (ADR-180) is
    #: the UMAP door again — the galaxy map is that projection plus the community
    #: placement, so it asks the same extra and refuses with the same sentence — and it
    #: is the DEFAULT, because a person who asked for the galaxy map should get it by
    #: opening the drawer, not by finding a dropdown.
    layout: MapLayout = "galaxies"


class DocumentsOpenFileCommand(Command):
    """Hand ONE indexed file to the operating system's own association (ADR-170).

    The sibling of :class:`AboutOpenReportCommand`, and it inherits that command's worry while
    answering it differently: ``open_report`` takes NO path because any path handed to it would
    be a file this process opens on a client's say-so, chosen out of two names this build
    carries. This one DOES carry a path, and what makes it safe is not on the wire but in the
    store: the path must already be a row this index created — ``update_file``/``remove_file``'s
    keying, word for word — so the set of files that can ever be opened is exactly the corpus
    the person declared, never an arbitrary path typed at a socket. The effect is deliberately
    the machine's OWN association (``ShellExecute``, the hand-off ``helppages.py`` proved on
    this Windows): the person asked that a pdf open in the reader their machine binds to
    ``.pdf``, and no table of ours gets to second-guess that binding.

    Person's press only: there is no model-side verb for opening files (SECURITY section 6
    grows the line that this panel now launches processes), and no test and no probe may ever
    press a ball — a press here hands a real file to a real application.
    """

    type: Literal["documents.open_file"]
    path: str = Field(min_length=1, max_length=4096)


class DocumentsPickFolderCommand(Command):
    """Open the folder dialog on the machine that runs the sidecar (ADR-172).

    NO fields at all — and that absence is the design: the picker takes no path,
    cannot name a scope, and the path is born inside the person's own native dialog.
    The webview cannot open this dialog itself, and both halves of that are measured,
    not inferred: the capabilities file grants the page zero Tauri permissions by
    written law, and a Chromium folder pick hands over ``File`` objects with relative
    names only — an absolute path never leaves the page. So the dialog rides the
    sidecar, the same hand 170 proved for ``documents.open_file``.

    Person's press only: there is no model-side verb for raising a dialog (SECURITY
    section 6), and no test and no probe may ever press the browse button — a real
    dialog lives OUTSIDE the webview, unreachable and undismissable by any CDP
    driver, and leaving one open on the person's desktop is worse than pressing a
    ball. The fake tiers patch the dialog the way they patch ``os.startfile``.
    """

    type: Literal["documents.pick_folder"]


#: The save frame's ceiling on its base64 payload: one picture's ceiling —
#: ``mcp/client.py``'s ``MAX_RESULT_IMAGE_BYTES``, 2 MiB — seen in base64, four chars per
#: three bytes rounded up. A frame too big to hold a legal picture dies at the parse like
#: any other malformed frame, instead of reaching a handler and being measured there.
#: ``events.py`` does not import ``mcp.client`` to write the number down — that side of
#: the line already imports this one — so a test ties the two numbers instead
#: (``test_the_save_command_carries_bytes_and_a_suggestion_and_never_a_path``).
MAX_PICTURE_SAVE_BASE64_CHARS = 4 * -(-(2 * 1024 * 1024) // 3)  # = 2 796 204


class PictureSaveCommand(Command):
    """Write a copy of ONE picture this page is showing, where the person's own dialog
    says (ADR-191).

    The webview cannot write a file, and both halves of that are measured, not inferred:
    the capabilities file grants the page zero Tauri permissions — the same law
    :class:`DocumentsPickFolderCommand` cites — and a Chromium download is a bar along
    the bottom of the window, not the classic name-and-place dialog this press is for.
    So the bytes ride back over the socket, the sidecar raises its own dialog, and the
    sidecar writes the one file.

    Safe rather than a hole because of what the frame does NOT carry: no path. The place
    is born in the person's dialog exactly like the pick's; ``suggested`` only prefills
    the name box, and the sidecar strips any directory out of it before the dialog ever
    sees it (pinned through the wire-tier recorder). The bytes are not trusted either:
    the handler re-sniffs them with the one sniffer ADR-152 shares with the attachment
    side, and refuses what is not a picture this page paints — a save button that only
    ever carries a png cannot be talked into carrying an .exe.

    Person's press only: there is no model-side verb for raising a dialog (SECURITY
    section 6), and no test and no probe may ever press the save button — the dialog
    lives OUTSIDE the webview, unreachable and undismissable by any CDP driver. The fake
    tiers patch ``ospick.save_picture`` the way they patch ``pick_directory``.
    """

    type: Literal["pictures.save"]
    #: The picture, base64 — the same bytes the ``<img>`` already paints.
    data: str = Field(min_length=1, max_length=MAX_PICTURE_SAVE_BASE64_CHARS)
    #: A name to prefill the dialog's box with. A suggestion only: the person types over
    #: it, the dialog decides the place, and any place inside this string is stripped
    #: before the dialog opens.
    suggested: str = Field(default="", max_length=128)


class AboutOpenReportCommand(Command):
    """Hand this build's licence report to the operating system.

    The same shape as :class:`HelpOpenCommand`, and for the same reason: the webview is granted
    no Tauri capabilities, so the page cannot open a file itself, and a command that *took* a
    path would put this process in the business of opening whatever a client names. The path is
    chosen here, out of the two names this build can carry, and the client decides only whether.
    """

    type: Literal["about.open_report"]


AnyCommand = Annotated[
    TurnSubmitCommand
    | TurnCancelCommand
    | ThinkingShowCommand
    | HealthRefreshCommand
    | LlmTestCommand
    | RagTestCommand
    | ConversationNewCommand
    | HistoryListCommand
    | HistoryDeleteCommand
    | HistoryExportCommand
    | HistoryLoadCommand
    | SecurityListCommand
    | SettingsUpdateCommand
    | SettingsRestartCommand
    | VoiceStartCommand
    | VoiceStopCommand
    | VoiceInterruptCommand
    | ApprovalDecideCommand
    | ApprovalsRevokeCommand
    | MemoryRememberCommand
    | MemoryCorrectCommand
    | MemoryForgetCommand
    | MemoryResolveCommand
    | MemoryListCommand
    | DreamRunCommand
    | DreamCancelCommand
    | DreamDecideCommand
    | DreamListCommand
    | JobCreateCommand
    | JobUpdateCommand
    | JobDeleteCommand
    | JobRunCommand
    | JobCancelCommand
    | JobListCommand
    | QueueAddCommand
    | QueueListCommand
    | QueueCancelCommand
    | QueueRemoveCommand
    | SkillCreateCommand
    | SkillUpdateCommand
    | SkillDeleteCommand
    | SkillDistilCommand
    | SkillListCommand
    | SkillSearchCommand
    | SkillInstallCommand
    | SkillUpdateSourceCommand
    | McpAddCommand
    | McpInstallBundleCommand
    | McpRemoveCommand
    | McpSetEnabledCommand
    | McpSetLimitsCommand
    | McpSetDismissedCommand
    | McpSetToolEnabledCommand
    | McpGrantToolCommand
    | McpSetClassifyCommand
    | McpSetHeadCommand
    | McpUpdateCommand
    | McpSearchCommand
    | McpListCommand
    | HelpOpenCommand
    | AboutRefreshCommand
    | AboutOpenReportCommand
    | DocumentsListCommand
    | DocumentsAddSourceCommand
    | DocumentsRemoveSourceCommand
    | DocumentsIndexCommand
    | DocumentsStopCommand
    | DocumentsWalkAllCommand
    | DocumentsUpdateFileCommand
    | DocumentsRemoveFileCommand
    | DocumentsMapCommand
    | DocumentsOpenFileCommand
    | DocumentsPickFolderCommand
    | PictureSaveCommand,
    Field(discriminator="type"),
]


class _CommandEnvelope(BaseModel):
    # The discriminated union resolves the concrete command from its "type" field.
    command: AnyCommand


def parse_command(raw: dict[str, Any]) -> AnyCommand | None:
    # The concrete union, not the base class: the caller dispatches on ``.type`` and mypy
    # can only narrow the payload fields if the return type keeps the members.
    """Parse an inbound message.

    Unknown or malformed messages return ``None`` rather than raising: a newer UI must
    not be able to take the backend down, and neither should a typo. A ``None`` here is not
    the whole answer — :func:`command_rejection` says whether the message was unknown or was
    a command this backend refused, which are two different things to tell a person.
    """
    command, _ = _validate_command(raw)
    return command


def command_rejection(raw: dict[str, Any]) -> str | None:
    """Why a message that looked like a command was refused, or ``None`` when it is simply unknown.

    The distinction is the whole point of the function. A command type this backend has never heard
    of is a newer page talking to an older backend, and the documented answer is to ignore it — that
    is what stops a protocol bump from turning into a wall of refusals on every frame. A type it
    *has* heard of, arriving with a field this backend will not take, is a command someone pressed a
    button for, and ignoring it is the silent nothing the rest of this contract exists to avoid: the
    panel waits for a frame that is never coming.

    The validation runs a second time on this path only, which is the cost of keeping
    :func:`parse_command`'s return type a command rather than a result object.
    """
    _, failure = _validate_command(raw)
    if failure is None:
        return None
    errors = failure.errors()
    # A discriminator that matched no member is the unknown-type case; anything else is a field of a
    # command this backend knows how to spell.
    if any(error["type"] in ("union_tag_invalid", "union_tag_not_found") for error in errors):
        return None
    first = errors[0]
    # The location pydantic reports starts at the envelope and then names the union member it
    # matched, so it reads ``command.turn.submit.text``. The person pressed a button on a turn, not
    # on a member of a union: the envelope and the tag are dropped and the field path is what is
    # left, which is also the name the panel's own input carries.
    parts = [part for part in first["loc"][1:] if part != raw.get("type")]
    field = ".".join(str(part) for part in parts) or "the command"
    # Truncated because the frame is published to every window, and some of pydantic's messages
    # quote the offending input back. The input came from one client; repeating all of it under
    # another window's notice is not information that window asked for.
    return f"{field} was not accepted: {first['msg'].lower()}"[:200]


def _validate_command(raw: dict[str, Any]) -> tuple[AnyCommand | None, ValidationError | None]:
    try:
        return _CommandEnvelope.model_validate({"command": raw}).command, None
    except ValidationError as exc:
        return None, exc
