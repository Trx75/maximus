"""Strata provider — the only module that speaks Strata's HTTP dialect.

Behaviour is pinned to what was measured on the running server (docs/DECISIONS.md):

* ``delta.reasoning_content`` arrives interleaved with ``delta.content``; both are
  parsed, but reasoning is tagged so it can never be forwarded to the UI (ADR-004).
* ``: keep-alive`` comment lines appear between chunks and must be ignored.
* Tool calls stream as fragments keyed by index and are reassembled + JSON-validated
  here; an unparseable call raises rather than being executed on a guess (ADR / SECURITY).
* Closing the response aborts generation server-side (ADR-005) — that is how cancel works.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator, Mapping, Sequence
from time import monotonic
from typing import Any

import httpx
from pydantic import ValidationError

from .types import (
    ContentDelta,
    GenerationParams,
    HealthSnapshot,
    Message,
    ModelInfo,
    PerfHistory,
    PerfSnapshot,
    ProviderError,
    ProviderUnavailable,
    ReasoningDelta,
    StreamEnd,
    StreamEvent,
    ToolCallReady,
    Usage,
)
from .wire import (
    DONE_CHUNK,
    collect_tool_fragment,
    finalize_tool_calls,
    iter_sse,
    json_or_empty,
    map_finish,
    openai_message_payload,
    retry_wait_s,
    retryable_status,
    safe_url,
    usage_from,
)

log = logging.getLogger("maximus.llm")

_MAX_ERROR_BODY = 500
_RETRY_BACKOFF_S = 0.6
_GIB = 1024**3


class StrataProvider:
    """Async client for a Strata (OpenAI-compatible) inference server."""

    #: What the log and the performance panel call this engine. Every provider declares one now
    #: that a build can hold five of them and the person has to be able to tell which one a number
    #: came from; without it the swap log reads "inference engine is now unknown".
    engine_name = "strata"

    def __init__(
        self,
        base_url: str,
        *,
        model: str = "",
        timeout_s: float = 120.0,
        connect_timeout_s: float = 5.0,
        max_retries: int = 2,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._model = model or None
        self._max_retries = max(0, int(max_retries))
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout_s, connect=connect_timeout_s, write=10.0),
        )
        # The last metrics read, kept so the next one can be compared against it — that is how
        # the engine's sample period gets measured instead of assumed. See ``_note_samples``.
        self._perf_history: PerfHistory | None = None
        self._perf_at: float | None = None
        self._perf_period_s: float | None = None

    # ------------------------------------------------------------------ discovery

    async def health(self) -> HealthSnapshot:
        """Aggregate /health and /status. Never raises: unreachable is a state, not a crash."""
        started = monotonic()
        try:
            health_res, status_res = await asyncio.gather(
                self._client.get("/health"),
                self._client.get("/status"),
                return_exceptions=True,
            )
        except httpx.HTTPError as exc:  # pragma: no cover - gather returns, rarely raises
            return HealthSnapshot(reachable=False, detail=type(exc).__name__)

        if isinstance(health_res, BaseException) or health_res.status_code != 200:
            return HealthSnapshot(
                reachable=False,
                latency_ms=_ms(started),
                detail=_reason(health_res),
            )

        health: dict[str, Any] = json_or_empty(health_res)
        status: dict[str, Any] = {}
        if not isinstance(status_res, BaseException) and status_res.status_code == 200:
            status = json_or_empty(status_res)

        try:
            return HealthSnapshot(
                reachable=True,
                loaded=bool(health.get("loaded")),
                model=health.get("model"),
                max_context=health.get("max_context"),
                busy=status.get("busy"),
                queued=status.get("queued"),
                phase=status.get("phase"),
                generated=status.get("generated"),
                tokens_per_s=status.get("tokens_per_s"),
                latency_ms=_ms(started),
            )
        except ValidationError as exc:
            # Every value above comes off the engine's JSON unexamined, so a field that answers
            # with a shape this build does not hold — ``phase`` as an object, ``queued`` as a
            # string of words — is refused by the model rather than coerced. "Never raises" is the
            # contract the status panel and the startup probe both rely on, and the honest answer
            # to an unreadable field is a snapshot that says the engine answered and this build
            # could not read what it said — not an exception out of the health check.
            log.warning("strata /health or /status answered an unreadable shape: %s", exc)
            return HealthSnapshot(
                reachable=True,
                latency_ms=_ms(started),
                detail="the engine answered, but not in fields this build understands",
            )

    async def metrics(self) -> PerfSnapshot:
        """``GET /metrics`` — the engine's own instrument panel. Never raises.

        Measured on 2026-10-17 against the server actually running here (Strata 0.1.43):
        ``/metrics`` answers 200 with the JSON that feeds the engine's monitor tab, while the
        address that tab is opened at, ``http://127.0.0.1:8080/#monitor``, has no server route
        behind it — ``GET /monitor`` answers 404 ``{"error": {"message": "not found"}}``. The
        hash is a route in the engine's single-page UI. So the panel reads ``/metrics`` and
        says so in the log rather than pretending a browser URL is an API.
        """
        started = monotonic()
        try:
            res = await self._client.get("/metrics")
        except httpx.HTTPError as exc:
            return PerfSnapshot(
                reachable=False,
                detail=type(exc).__name__,
                latency_ms=_ms(started),
                provider=self.engine_name,
            )

        if res.status_code == 404:
            # Reachable, and honest about what it does not offer. An engine that predates
            # /metrics is a working engine with no instrument panel, and the UI has to be able
            # to say that instead of showing a disconnected gauge.
            return PerfSnapshot(
                reachable=True,
                detail="this engine exposes no /metrics",
                latency_ms=_ms(started),
                capabilities=(),
                provider=self.engine_name,
            )
        if res.status_code != 200:
            return PerfSnapshot(
                reachable=False,
                detail=f"/metrics returned {res.status_code}",
                latency_ms=_ms(started),
                provider=self.engine_name,
            )

        body = json_or_empty(res)
        engine = _mapping(body.get("engine"))
        live = _mapping(body.get("live"))
        hardware = _mapping(body.get("hardware"))
        static = _mapping(body.get("hardware_static"))
        history = _mapping(body.get("history"))
        last = _mapping((body.get("requests") or [{}])[0] if body.get("requests") else {})

        series = PerfHistory(
            decode_tok_s=_series(history, "tok_s"),
            prefill_tok_s=_series(history, "prefill_tok_s_mean"),
            gpu_util=_series(history, "gpu_util"),
            vram_used_gib=_series_gib(history, "gpu_mem_used"),
            gpu_temp_c=_series(history, "gpu_temp"),
            gpu_power_w=_series(history, "gpu_power"),
            cpu_pct=_series(history, "cpu"),
            disk_read_mb_s=_series(history, "disk_read_mb"),
            ram_used_gib=_series_gib(history, "ram_used"),
            pcie_rx_mb_s=_series(history, "gpu_pcie_rx_mb"),
        )
        period = self._note_samples(series, monotonic())

        # The context is only counted while a request is running; measured on 2026-10-17, every
        # `live` field was null while the engine was idle. The engine's own request log is
        # newest-first, so `requests[0]` is the last one it served — a context fill from there
        # is a real number about the recent past, and `engine_state` is what lets the panel say
        # which of the two it is.
        context_used = _first_int(live, "prompt_total", "prompt_tokens")
        if context_used is None:
            context_used = _first_int(last, "prompt_total", "prompt_tokens")

        # How much of the machine's recent past a graph covers, stated only once the period has
        # actually been measured by this process.
        window_s = (
            round(period * len(series.gpu_util), 1) if period and series.gpu_util else None
        )

        return PerfSnapshot(
            reachable=True,
            latency_ms=_ms(started),
            model=_str(engine, "model"),
            version=_str(engine, "version"),
            gpu_name=_str(static, "gpu_name"),
            engine_state=_str(live, "state"),
            phase=_str(live, "phase"),
            queued=_int(live, "queued"),
            generated=_int(live, "generated"),
            max_tokens=_int(live, "max_tokens"),
            elapsed_s=_num(live, "elapsed_s"),
            decode_tok_s=_num(live, "tok_s"),
            prefill_tok_s=_num(live, "prefill_tok_s_mean"),
            last_decode_tok_s=_num(last, "decode_tok_s"),
            gpu_util=_num(hardware, "gpu_util"),
            gpu_temp_c=_num(hardware, "gpu_temp"),
            gpu_power_w=_num(hardware, "gpu_power"),
            gpu_power_limit_w=_num(hardware, "gpu_power_limit"),
            vram_used_gib=_gib(hardware, "gpu_mem_used"),
            vram_total_gib=_gib(hardware, "gpu_mem_total"),
            cpu_pct=_num(hardware, "cpu"),
            ram_used_gib=_gib(hardware, "ram_used"),
            ram_total_gib=_gib(hardware, "ram_total"),
            disk_read_mb_s=_num(hardware, "disk_read_mb"),
            disk_write_mb_s=_num(hardware, "disk_write_mb"),
            pcie_rx_mb_s=_num(hardware, "gpu_pcie_rx_mb"),
            context_used=context_used,
            context_max=_int(engine, "max_context") or _int(engine, "context"),
            history=series,
            sample_period_s=period,
            window_s=window_s,
            # Every group, because every group was measured in this engine's payload on
            # 2026-10-17 (ADR-044's table): hardware, hardware_static, live and the ten
            # 60-sample history series. A frame that claimed fewer would hide numbers the
            # engine is actually producing.
            capabilities=("rates", "context", "gpu", "host", "history"),
            provider=self.engine_name,
        )

    def _note_samples(self, series: PerfHistory, at: float) -> float | None:
        """Estimate the engine's sample period by watching its ring buffer move.

        The engine never states how often it samples. It was measured at 1.076 s on
        2026-10-17 — two reads 30.12 s apart, the buffer shifted by 28 samples — and that is a
        property of that build under that load, not a constant. So the panel is allowed to say
        "about a minute of history" only once this process has actually compared two reads,
        and says "60 samples" until then.
        """
        previous, previous_at = self._perf_history, self._perf_at
        self._perf_history, self._perf_at = series, at
        if previous is None or previous_at is None or previous_at >= at:
            return self._perf_period_s
        shift = _buffer_shift(previous.gpu_util, series.gpu_util)
        if shift:
            self._perf_period_s = round((at - previous_at) / shift, 3)
        return self._perf_period_s

    async def list_models(self) -> list[ModelInfo]:
        try:
            res = await self._client.get("/v1/models")
            res.raise_for_status()
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"model discovery failed: {type(exc).__name__}") from exc

        data = json_or_empty(res).get("data") or []
        return [
            ModelInfo(
                id=item["id"],
                context=(item.get("meta") or {}).get("n_ctx"),
                status=(item.get("status") or {}).get("value")
                if isinstance(item.get("status"), dict)
                else None,
            )
            for item in data
            if isinstance(item, dict) and item.get("id")
        ]

    async def resolve_model(self) -> str:
        """Never assume the model id: a configured value wins, otherwise ask the server."""
        if self._model:
            return self._model
        models = await self.list_models()
        loaded = next((m for m in models if m.status == "loaded"), None) or (
            models[0] if models else None
        )
        if loaded is None:
            raise ProviderUnavailable("no model is served")
        self._model = loaded.id
        return loaded.id

    # -------------------------------------------------------------------- streaming

    async def stream(
        self, messages: list[Message], params: GenerationParams
    ) -> AsyncGenerator[StreamEvent]:
        # An id is required by this API and ``llm.model`` is empty by default, meaning "discover",
        # so the discovery has to happen here, in front of the first turn. The other three
        # dialects each did this on their own stream path; this one sent ``{"model": ""}`` on
        # every turn and left the engine to decide which of its models answers.
        model = params.model or self._model or await self.resolve_model()
        body = self._request_body(messages, params, model)
        attempt = 0

        while True:
            emitted = False
            try:
                async with self._client.stream(
                    "POST", "/v1/chat/completions", json=body
                ) as response:
                    if response.status_code >= 400:
                        detail = (await response.aread()).decode("utf-8", "replace")[
                            :_MAX_ERROR_BODY
                        ]
                        retryable = retryable_status(response.status_code)
                        # A 503 here is usually the engine mid-load of the model this request
                        # named, and a 429 is its queue full — both are moments, and the engine
                        # says how long. Retrying while nothing has been emitted is the same rule
                        # the connect-error path below applies.
                        if retryable and not emitted and attempt < self._max_retries:
                            attempt += 1
                            await asyncio.sleep(
                                retry_wait_s(response, attempt, _RETRY_BACKOFF_S)
                            )
                            continue
                        raise ProviderError(
                            f"http_{response.status_code}",
                            f"generation rejected: {detail}",
                            retryable=retryable,
                        )

                    request_id: str | None = None
                    finish_reason: str | None = None
                    usage: Usage | None = None
                    tool_fragments: dict[int, dict[str, str]] = {}
                    # Either of these is the server saying it finished writing. Neither is a
                    # guess about the answer being complete: see the check after the loop.
                    said_done = False

                    async for chunk in iter_sse(response.aiter_lines()):
                        if chunk is DONE_CHUNK:
                            said_done = True
                            continue
                        if chunk.get("error"):
                            raise ProviderError(
                                "stream_error",
                                str(chunk["error"])[:_MAX_ERROR_BODY],
                                retryable=False,
                            )
                        request_id = chunk.get("id") or request_id
                        if chunk.get("usage"):
                            usage = usage_from(chunk["usage"])

                        for choice in chunk.get("choices") or []:
                            if not isinstance(choice, dict):
                                continue
                            delta = choice.get("delta") or {}
                            content = delta.get("content")
                            if isinstance(content, str) and content:
                                emitted = True
                                yield ContentDelta(text=content)

                            reasoning = delta.get("reasoning_content")
                            if isinstance(reasoning, str) and reasoning:
                                emitted = True
                                yield ReasoningDelta(text=reasoning)

                            for frag in delta.get("tool_calls") or []:
                                emitted = True
                                collect_tool_fragment(tool_fragments, frag)

                            if choice.get("finish_reason"):
                                finish_reason = choice["finish_reason"]

                    if not said_done and finish_reason is None:
                        # Nothing on this wire says the server stopped writing: no sentinel and no
                        # ``finish_reason`` in any choice. That is a socket that fell over, and half
                        # an answer reported as a finished one is stored as the assistant's reply.
                        # Ollama's path has refused this shape since it was written; this one used
                        # to call it a clean stop.
                        raise ProviderError(
                            "stream_truncated",
                            "the stream ended without a finish reason or a done sentinel — a "
                            "truncated stream is not a finished answer",
                            retryable=not emitted,
                        )

                    if finish_reason == "length":
                        # The budget ran out, quite possibly mid-arguments. Reassembling a call
                        # the engine never finished writing raises ``MalformedToolCall``, which
                        # blames the model for a setting the person can raise — and buries the
                        # one finish reason the runtime acts on.
                        log.warning(
                            "the token budget ran out with %d tool call(s) unfinished",
                            len(tool_fragments),
                        )
                    else:
                        for call in finalize_tool_calls(tool_fragments):
                            yield ToolCallReady(call=call)

                    yield StreamEnd(
                        finish_reason=map_finish(finish_reason, bool(tool_fragments)),
                        usage=usage,
                        request_id=request_id,
                    )
                    return

            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # Nothing was produced yet, so a retry cannot duplicate output.
                if emitted or attempt >= self._max_retries:
                    raise ProviderUnavailable(
                        f"cannot reach {safe_url(self.base_url)}: {exc}"
                    ) from exc
                attempt += 1
                await asyncio.sleep(_RETRY_BACKOFF_S * attempt)
            except httpx.TimeoutException as exc:
                raise ProviderError(
                    "timeout",
                    f"no response within the read timeout ({exc})",
                    retryable=not emitted,
                ) from exc
            except httpx.HTTPError as exc:
                raise ProviderUnavailable(f"transport failure: {type(exc).__name__}") from exc

    async def complete(self, messages: list[Message], params: GenerationParams) -> str:
        """Non-streaming convenience used by internal workers (dream, summarisation)."""
        parts: list[str] = []
        # ``aclosing`` so the HTTP response the stream holds is released even if this loop stops
        # early. It runs to the end today; the point of the frame is that a later budget check or
        # a break inside it cannot turn "the worker gave up on the answer" into a response left
        # open until the generator is collected.
        async with contextlib.aclosing(self.stream(messages, params)) as events:
            async for event in events:
                if isinstance(event, ContentDelta):
                    parts.append(event.text)
        return "".join(parts)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # -------------------------------------------------------------------- internals

    def _request_body(
        self, messages: list[Message], params: GenerationParams, model: str
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model,
            "messages": [openai_message_payload(m) for m in messages],
            "max_tokens": params.max_tokens,
            "temperature": params.temperature,
            "stream": True,
        }
        if params.top_p is not None:
            body["top_p"] = params.top_p
        if params.stop:
            body["stop"] = params.stop
        if params.reasoning_effort and params.reasoning_effort != "auto":
            body["reasoning_effort"] = params.reasoning_effort
        if params.tools:
            body["tools"] = params.tools
        return body


# The SSE parser lives in ``llm/wire.py``: it is not a Strata thing, it is what an
# OpenAI-shaped stream is, and three more providers now read the same shape.


def _reason(result: Any) -> str:
    if isinstance(result, BaseException):
        return type(result).__name__
    if isinstance(result, httpx.Response):
        return f"http_{result.status_code}"
    return "unknown"


def _ms(started: float) -> float:
    return round((monotonic() - started) * 1000, 1)


# --------------------------------------------------------------------- metrics parsing
#
# Every reader below returns None instead of a default. A missing field in the engine's
# instrument panel is a thing this build does not know, and `0` is a number the panel would
# print as if it had measured it. Measured on 2026-10-17: the idle engine itself sends nulls
# for the whole `live` block, so "absent" is a normal state of this payload and not an error.


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _str(source: Mapping[str, Any], key: str) -> str | None:
    value = source.get(key)
    return value if isinstance(value, str) and value else None


def _num(source: Mapping[str, Any], key: str) -> float | None:
    value = source.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 2)


def _int(source: Mapping[str, Any], key: str) -> int | None:
    value = source.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return int(value)


def _first_int(source: Mapping[str, Any], *keys: str) -> int | None:
    """The first field the engine answered, in preference order — and a 0 IS an answer.

    The chain this replaces was written with ``or``, and ``or`` cannot tell "this field holds 0"
    from "this field is missing": the audit's strata.py:214 finding is a live context count of 0
    falling through to the other field, landing on ``None``, and being filled from the PREVIOUS
    request in the engine's log — a number about the recent past printed as if it were what is
    running now. Preference chains over reported numbers have to test for ``None``, not for
    truthiness.
    """
    for key in keys:
        value = _int(source, key)
        if value is not None:
            return value
    return None


def _gib(source: Mapping[str, Any], key: str) -> float | None:
    """Bytes as GiB. The engine reports bytes; its own monitor tab divides by 1024³.

    The unit is in the field name on purpose: "23.5" on its own is the sort of number a panel
    gets wrong by one binary prefix, and GB/GiB disagree by 7% at this size.
    """
    value = _num(source, key)
    return None if value is None else round(value / _GIB, 2)


def _series(history: Mapping[str, Any], key: str) -> tuple[float | None, ...]:
    raw = history.get(key)
    if not isinstance(raw, list):
        return ()
    out: list[float | None] = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            out.append(None)  # a sample the engine did not take — kept, not zeroed
        else:
            out.append(round(float(value), 2))
    return tuple(out)


def _series_gib(history: Mapping[str, Any], key: str) -> tuple[float | None, ...]:
    return tuple(None if v is None else round(v / _GIB, 2) for v in _series(history, key))


def _buffer_shift(older: Sequence[float | None], newer: Sequence[float | None]) -> int | None:
    """How many samples a ring buffer advanced between two reads, or None if that cannot be told.

    The buffer is oldest-first, so the tail of the older read reappears at the head of the
    newer one, shifted by however many samples were appended in between. Matching needs a run
    of at least four samples: one equal pair proves nothing on a machine whose GPU load sits
    at 99 for a minute at a time.
    """
    for shift in range(1, min(len(older), len(newer))):
        span = min(len(older) - shift, len(newer))
        if span < 4:
            return None
        if all(_same_sample(older[shift + i], newer[i]) for i in range(span)):
            return shift
    return None


def _same_sample(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return a == b or abs(a - b) <= 1e-6 * max(1.0, abs(a))
