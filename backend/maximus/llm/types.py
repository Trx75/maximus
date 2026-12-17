"""Typed vocabulary shared by every provider implementation.

Nothing here knows about Strata, the UI, tools or memory. A provider turns HTTP bytes
into these objects and stops.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Role = Literal["system", "user", "assistant", "tool"]
FinishReason = Literal["stop", "length", "tool_calls", "cancelled", "error"]


class MessageImage(BaseModel):
    """One picture riding on a message, as raw base64 — provider-neutral by construction (ADR-152).

    Not a data URL: each dialect spells the same picture differently (OpenAI-shaped servers
    want ``data:<mime>;base64,…`` inside an ``image_url`` part, Anthropic wants a ``source``
    object, Ollama's native chat wants the bare base64 in an ``images`` list), so the type
    carries the two facts all three need — the type and the bytes — and every adapter composes
    its own shape. Who reads a file's bytes to fill this is decided once, in
    ``store/attachments.py``, from the bytes themselves; the runtime never opens a file.
    """

    model_config = ConfigDict(extra="forbid")

    media_type: str
    data: str


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Role
    content: str | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    #: Pictures attached to *this* message, sent to the model as first intent (ADR-152). Only ever
    #: populated on the user message of the turn that carried them: history — in memory and replayed
    #: from the store — stays text-only, which is what keeps the two replay paths identical and the
    #: picture's token cost bounded to the turn it arrived on.
    images: list[MessageImage] | None = None


class ToolCall(BaseModel):
    """A validated tool call. ``arguments`` is parsed JSON, never a raw string."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    raw_arguments: str = ""


class Usage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


class GenerationParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = ""
    max_tokens: int = 2048
    temperature: float = 0.6
    top_p: float | None = None
    reasoning_effort: str | None = None
    stop: list[str] = Field(default_factory=list)
    tools: list[dict[str, Any]] = Field(default_factory=list)


class ModelInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    context: int | None = None
    status: str | None = None


class HealthSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reachable: bool
    loaded: bool | None = None
    model: str | None = None
    max_context: int | None = None
    busy: bool | None = None
    queued: int | None = None
    phase: str | None = None
    generated: int | None = None
    tokens_per_s: float | None = None
    latency_ms: float | None = None
    version: str | None = None
    detail: str | None = None


class PerfHistory(BaseModel):
    """The engine's own sampled series, oldest sample first.

    Named one field per series rather than as a dict because the panel draws a graph per
    field, and a dict lets a key the UI has never seen through to a component that has to
    guess what unit it is holding.

    A ``None`` inside a series is a sample the engine did not take, and it stays a ``None``
    rather than becoming a zero. Measured on Strata 0.1.43 on 2026-10-17: the prefill series
    held 6 nulls in its last 8 samples while the engine sat idle, and a graph that printed
    those as 0 t/s would be reporting a prefill rate of zero — a measurement — instead of
    "there was nothing to measure".
    """

    model_config = ConfigDict(extra="forbid")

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


#: The groups of numbers an instrument panel can hold. Named in groups rather than per field
#: because the question the panel asks is not "is this field null" — it already handles a null
#: — but "does this engine measure GPUs at all", which is a property of the engine and not of
#: one reading.
MetricGroup = Literal["rates", "context", "gpu", "host", "history"]


class PerfSnapshot(BaseModel):
    """What the inference server says about itself and about the machine it is running on.

    Every number here was read from the engine, including the ones about the GPU: Maximus does
    not sample the machine, because a second sampler would be a second opinion on the same
    hardware and the panel would then have to say which opinion it was showing. The engine
    already samples (measured: 1.076 s between samples, a 60-sample ring buffer) and already
    publishes it, so this is a copy of one source and not a measurement of our own.
    """

    model_config = ConfigDict(extra="forbid")

    reachable: bool
    detail: str | None = None
    latency_ms: float | None = None
    model: str | None = None
    version: str | None = None
    gpu_name: str | None = None
    #: What the engine is doing: ``generating`` or ``idle``, as the engine spells it.
    engine_state: str | None = None
    phase: str | None = None
    queued: int | None = None
    generated: int | None = None
    max_tokens: int | None = None
    elapsed_s: float | None = None
    #: The rate of the generation happening now. ``None`` when nothing is generating — which
    #: is not zero, and is why the panel shows a dash rather than a number.
    decode_tok_s: float | None = None
    prefill_tok_s: float | None = None
    #: The rate of the last finished request, from the engine's own request log. Kept apart
    #: from ``decode_tok_s`` because the panel has to be able to say "last run" out loud.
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
    #: Tokens held in the context right now, and the window that holds them.
    context_used: int | None = None
    context_max: int | None = None
    history: PerfHistory = PerfHistory()
    #: Which groups this engine measures at all. ``None`` means the frame does not say — the
    #: shape a build older than this field sends, and the panel then draws everything, as it
    #: always did. An empty tuple is the opposite claim: this engine measures none of them,
    #: which is what a cloud API answers, and the panel then says so instead of printing a
    #: wall of em dashes.
    capabilities: tuple[MetricGroup, ...] | None = None
    #: Who produced the numbers in this frame. ``"engine"`` is the case ADR-044 was written
    #: about: the engine samples its own machine and Maximus copies it. ``"maximus"`` is what a
    #: cloud engine forces instead — nobody at Anthropic is going to tell this application
    #: about a GPU it cannot see, so the only honest figures are the ones taken from the
    #: request Maximus itself made, and the panel has to label them as that.
    measured_by: Literal["engine", "maximus"] = "engine"
    #: Which provider implementation answered, so the panel can name the engine it is
    #: describing rather than implying every engine is Strata.
    provider: str | None = None
    #: How far apart the engine's own samples are, measured by this process rather than
    #: reported by the engine — which never says. ``None`` until two reads have been compared.
    sample_period_s: float | None = None
    window_s: float | None = None


# ------------------------------------------------------------------ stream events


class ContentDelta(BaseModel):
    """Assistant-visible text. This is the only thing that may reach the UI."""

    text: str


class ReasoningDelta(BaseModel):
    """Private chain-of-thought. Consumed by the backend; never forwarded, never stored."""

    text: str


class ToolCallReady(BaseModel):
    call: ToolCall


class StreamEnd(BaseModel):
    finish_reason: FinishReason | None = None
    usage: Usage | None = None
    request_id: str | None = None


StreamEvent = ContentDelta | ReasoningDelta | ToolCallReady | StreamEnd


# ---------------------------------------------------------------------- exceptions


class ProviderError(RuntimeError):
    """A provider failure with a machine-readable code."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class ProviderUnavailable(ProviderError):
    def __init__(
        self, message: str = "inference server unreachable", *, retryable: bool = True
    ) -> None:
        super().__init__("provider_unavailable", message, retryable=retryable)


class MalformedToolCall(ProviderError):
    """The model emitted a tool call we could not parse. Never executed, never guessed at."""

    def __init__(self, message: str, *, raw: str = "") -> None:
        super().__init__("malformed_tool_call", message, retryable=False)
        self.raw = raw
