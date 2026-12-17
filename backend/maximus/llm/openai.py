"""OpenAI, and anything else that speaks ``/v1/chat/completions``.

One class serves two settings values — ``openai`` and ``custom`` — because they are the same
protocol at different addresses, and pretending otherwise would mean two places where the
request body is assembled. What differs is the endpoint and whether a key is expected, both
of which are arguments.

Nothing here was measured against api.openai.com: this machine has no OpenAI credential, and
spending the person's budget to prove a parser works is not how the rest of this suite is
built. The wire behaviour is pinned by ``tests/test_llm_openai.py`` against ``respx`` mocks
whose bodies are copied from OpenAI's documented stream events, and by the scripted server in
``scripts/engine-probe.mjs``. Where a vendor quirk is handled that this build has not seen
first-hand — the ``max_tokens`` → ``max_completion_tokens`` fallback below — the comment says
so instead of implying a measurement.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator
from time import monotonic
from typing import Any

import httpx

from .types import (
    ContentDelta,
    GenerationParams,
    HealthSnapshot,
    Message,
    ModelInfo,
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
    MAX_ERROR_BODY,
    collect_tool_fragment,
    error_detail,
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

_RETRY_BACKOFF_S = 0.6


class OpenAIProvider:
    """Async client for an OpenAI-compatible chat-completions server."""

    #: What ``settings.describe`` and the performance panel call this engine. A subclass sets
    #: it; the panel prints it, so it has to be the word the person chose in the picker.
    engine_name = "openai"

    def __init__(
        self,
        base_url: str,
        *,
        model: str = "",
        api_key: str = "",
        timeout_s: float = 120.0,
        connect_timeout_s: float = 5.0,
        max_retries: int = 2,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._model = model or None
        self._max_retries = max(0, int(max_retries))
        self._owns_client = client is None
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout_s, connect=connect_timeout_s, write=10.0),
        )
        # The last request this process made, kept so ``metrics()`` has something honest to
        # report about an engine that reports nothing about itself. Every field is measured by
        # this class, from the request it issued — not estimated, not assumed.
        self._last: _LastRequest | None = None
        self._last_failure: str | None = None

    # ----------------------------------------------------------------------- health

    async def health(self) -> HealthSnapshot:
        """``GET /models`` — the cheapest thing this API has that proves the key works.

        There is no ``/health`` on this API, and inventing one would report an endpoint the
        server does not have. A bad key and a dead server both arrive here as unreachable
        with the server's own words attached, which is the sentence the status chip needs.
        """
        started = monotonic()
        try:
            res = await self._client.get("/models")
        except httpx.HTTPError as exc:
            return HealthSnapshot(
                reachable=False, latency_ms=_ms(started), detail=type(exc).__name__
            )
        if res.status_code != 200:
            return HealthSnapshot(
                reachable=False,
                latency_ms=_ms(started),
                detail=f"models: {error_detail(res)}",
            )
        models = _model_list(res)
        return HealthSnapshot(
            reachable=True,
            loaded=True,
            model=self._model or (models[0].id if models else None),
            latency_ms=_ms(started),
            detail=f"{len(models)} model(s) listed" if models else None,
        )

    async def metrics(self) -> PerfSnapshot:
        """What Maximus measured, because this engine measures nothing it will share.

        No HTTP here, deliberately. The poll loop runs every couple of seconds (ADR-044), and
        a provider that answered it with a request would be billing the person for a gauge.
        The numbers below come from the last turn this process ran; the frame says
        ``measured_by: "maximus"`` so the panel can label them as that rather than letting them
        read like the engine's own instrument panel.
        """
        last = self._last
        if last is None:
            return PerfSnapshot(
                reachable=self._last_failure is None,
                detail=(
                    self._last_failure
                    or "this engine exposes no metrics endpoint, and no request has run yet"
                ),
                capabilities=(),
                measured_by="maximus",
                provider=self.engine_name,
            )

        snapshot = PerfSnapshot(
            reachable=True,
            detail="measured by Maximus on the last request; this engine exposes no metrics",
            latency_ms=last.first_token_ms,
            model=self._model,
            decode_tok_s=last.decode_tok_s,
            prefill_tok_s=last.prefill_tok_s,
            last_decode_tok_s=last.decode_tok_s,
            context_used=last.prompt_tokens,
            # Only the rates and the context figure: nothing on this API describes a GPU, a
            # machine, or a history of samples, and the panel hides those cards rather than
            # drawing them empty.
            capabilities=("rates", "context"),
            measured_by="maximus",
            provider=self.engine_name,
        )
        return snapshot

    async def list_models(self) -> list[ModelInfo]:
        try:
            res = await self._client.get("/models")
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"model discovery failed: {type(exc).__name__}") from exc
        if res.status_code != 200:
            raise ProviderUnavailable(f"model discovery failed: {error_detail(res)}")
        return _model_list(res)

    async def resolve_model(self) -> str:
        if self._model:
            return self._model
        models = await self.list_models()
        if not models:
            raise ProviderUnavailable("this engine lists no models")
        # Remembered, so the discovery is one request per client and not one per turn; a patch to
        # any engine field rebuilds the client and reads the list again.
        self._model = models[0].id
        return self._model

    # ---------------------------------------------------------------------- streaming

    async def stream(
        self, messages: list[Message], params: GenerationParams
    ) -> AsyncGenerator[StreamEvent]:
        # An id is required by this API, and `llm.model` is empty by default meaning "discover" —
        # so the discovery has to happen here, in front of the first turn, not nowhere. Same reason
        # as ``ollama.py``'s comment on the same line.
        model = params.model or self._model or await self.resolve_model()
        body = self._request_body(messages, params, model)
        attempt = 0
        # Set once, in one direction, if the server refuses ``max_tokens`` and names the other
        # spelling instead. A second refusal after the switch is a real error and is reported
        # as one — a client that kept swapping spellings would be guessing at the server.
        completion_tokens_spelling = False

        while True:
            emitted = False
            started = monotonic()
            first_token_ms: float | None = None
            try:
                async with self._client.stream(
                    "POST", "/chat/completions", json=body
                ) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        detail = error_detail(response)
                        # A documented OpenAI break: chat models released after mid-2024
                        # reject ``max_tokens`` and name ``max_completion_tokens`` instead.
                        # Not seen first-hand by this build — there is no OpenAI credential on
                        # this machine — so the switch is driven by the server's own complaint
                        # rather than by a guess about which model sits behind the endpoint,
                        # and it is allowed to happen once.
                        if (
                            response.status_code == 400
                            and not completion_tokens_spelling
                            and "max_tokens" in detail
                        ):
                            completion_tokens_spelling = True
                            # Rebuilt in place, and the order matters: a ``{**body, "new":
                            # body.pop("old")}`` display unpacks ``body`` *before* the pop runs, so
                            # the retry would have carried both spellings — a request that repeats
                            # the parameter the server just refused.
                            body["max_completion_tokens"] = body.pop("max_tokens")
                            continue
                        # The other 400 this client can meet on a ``custom`` endpoint:
                        # ``stream_options`` is an OpenAI extension rather than part of the shape
                        # every compatible server implements, and some answer its presence with a
                        # refusal. Dropping it costs the token figures in the performance panel
                        # and keeps the answer, which is the right trade; like the spelling switch
                        # above, it is driven by the server's own complaint and happens once.
                        if "stream_options" in body and "stream_options" in detail:
                            body.pop("stream_options")
                            continue
                        self._last_failure = f"http_{response.status_code}"
                        retryable = retryable_status(response.status_code)
                        # A refusal that names a moment rather than a request — rate limited,
                        # overloaded, server down — is retried the way a refused connection is:
                        # only while nothing has been emitted, so a retry cannot duplicate an
                        # answer, and only up to ``llm.max_retries``. The server's own
                        # ``Retry-After`` sets the wait when it sent one.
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

                    finish_reason: str | None = None
                    usage: Usage | None = None
                    tool_fragments: dict[int, dict[str, str]] = {}
                    # Either of these is the server saying it finished writing; see the check
                    # after the loop.
                    said_done = False

                    async for chunk in iter_sse(response.aiter_lines()):
                        if chunk is DONE_CHUNK:
                            said_done = True
                            continue
                        if chunk.get("error"):
                            self._last_failure = "stream_error"
                            # Capped like the other three dialects cap theirs: this text goes into
                            # a log line, a UI notice and a socket frame, and a gateway that injects
                            # a page of HTML under ``error`` would otherwise travel all three.
                            raise ProviderError(
                                "stream_error",
                                str(chunk["error"])[:MAX_ERROR_BODY],
                                retryable=False,
                            )
                        if chunk.get("usage"):
                            usage = usage_from(chunk["usage"])

                        for choice in chunk.get("choices") or []:
                            if not isinstance(choice, dict):
                                continue
                            delta = choice.get("delta") or {}
                            content = delta.get("content")
                            if isinstance(content, str) and content:
                                if first_token_ms is None:
                                    first_token_ms = _ms(started)
                                emitted = True
                                yield ContentDelta(text=content)
                            # Some servers on this protocol carry a thinking channel under
                            # this name. It is tagged as reasoning so it can never reach the
                            # transcript (ADR-004), whatever the server calls it. It still
                            # counts as a generated token — the same rule the Anthropic
                            # dialect states for ``thinking_delta``: prefill ends at the first
                            # token the model wrote, thinking or not, and a latency figure that
                            # means "first visible token" here and "first generated token"
                            # there is one metric reporting two things. Counting it as emitted
                            # is the same alignment: a stream that said something — reasoning
                            # or not — is not a stream that produced nothing, and the retry
                            # decision on a truncation reads that flag.
                            reasoning = delta.get("reasoning_content")
                            if isinstance(reasoning, str) and reasoning:
                                if first_token_ms is None:
                                    first_token_ms = _ms(started)
                                emitted = True
                                yield ReasoningDelta(text=reasoning)
                            for frag in delta.get("tool_calls") or []:
                                # A stream that is only writing a tool call has still said
                                # something. The Anthropic dialect sets this flag when a tool block
                                # opens and the Ollama one sets it per call; leaving it unset here
                                # made a tool-only answer indistinguishable from a stream that
                                # produced nothing, and it is this flag that the truncation and
                                # retry decisions below read. Not counted for ``first_token_ms``,
                                # which the other dialects likewise reserve for generated text.
                                emitted = True
                                collect_tool_fragment(tool_fragments, frag)
                            if choice.get("finish_reason"):
                                finish_reason = str(choice["finish_reason"])

                    if not said_done and finish_reason is None:
                        # No ``[DONE]`` and no ``finish_reason`` in any choice: nothing on this wire
                        # says the server stopped writing, so this is a socket that fell over. Half
                        # an answer reported as a finished one gets stored as the assistant's reply.
                        self._last_failure = "stream truncated"
                        raise ProviderError(
                            "stream_truncated",
                            "the stream ended without a finish reason or a done sentinel — a "
                            "truncated stream is not a finished answer",
                            retryable=not emitted,
                        )

                    if finish_reason == "length":
                        # The budget ran out, quite possibly mid-arguments. Reassembling a call
                        # the server never finished writing raises ``MalformedToolCall``, which
                        # blames the model for a setting the person can raise — and buries the
                        # one finish reason the runtime acts on.
                        log.warning(
                            "the token budget ran out with %d tool call(s) unfinished",
                            len(tool_fragments),
                        )
                    else:
                        for call in finalize_tool_calls(tool_fragments):
                            yield ToolCallReady(call=call)

                    ended = monotonic()
                    self._last = _LastRequest.from_stream(
                        started=started,
                        ended=ended,
                        first_token_ms=first_token_ms,
                        usage=usage,
                    )
                    self._last_failure = None
                    yield StreamEnd(
                        finish_reason=map_finish(finish_reason, bool(tool_fragments)),
                        usage=usage,
                    )
                    return

            except ProviderError:
                raise
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                endpoint = safe_url(self.base_url)
                self._last_failure = f"cannot reach {endpoint}"
                if attempt < self._max_retries and not emitted:
                    attempt += 1
                    await asyncio.sleep(_RETRY_BACKOFF_S * attempt)
                    continue
                raise ProviderUnavailable(f"cannot reach {endpoint}: {exc}") from exc
            except httpx.TimeoutException as exc:
                self._last_failure = "timeout"
                raise ProviderError(
                    "timeout",
                    f"no response within the read timeout ({exc})",
                    retryable=not emitted,
                ) from exc
            except httpx.HTTPError as exc:
                self._last_failure = f"transport failure: {type(exc).__name__}"
                raise ProviderUnavailable(f"transport failure: {type(exc).__name__}") from exc

    async def complete(self, messages: list[Message], params: GenerationParams) -> str:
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
            # Asked for because the performance panel's token figures come from this field.
            # Without it a stream on this protocol carries no usage at all.
            "stream_options": {"include_usage": True},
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


class CustomProvider(OpenAIProvider):
    """An OpenAI-compatible server at an address the person typed.

    Same protocol, different name, because the name is what the panel and the log show when
    saying where a key was sent. ``custom`` also has no default endpoint (``config.py``), so
    building one without an address is refused at the factory rather than here.
    """

    engine_name = "custom"


class _LastRequest:
    """One request's own timings and counters — the only performance facts a cloud API gives."""

    def __init__(
        self,
        *,
        first_token_ms: float | None,
        duration_s: float,
        usage: Usage | None,
    ) -> None:
        self.first_token_ms = first_token_ms
        self.duration_s = duration_s
        self.usage = usage

    @classmethod
    def from_stream(
        cls,
        *,
        started: float,
        ended: float,
        first_token_ms: float | None,
        usage: Usage | None,
    ) -> _LastRequest:
        return cls(
            first_token_ms=first_token_ms,
            duration_s=max(0.0, ended - started),
            usage=usage,
        )

    @property
    def completion_tokens(self) -> int | None:
        return self.usage.completion_tokens if self.usage else None

    @property
    def prompt_tokens(self) -> int | None:
        return self.usage.prompt_tokens if self.usage else None

    @property
    def decode_tok_s(self) -> float | None:
        """Tokens the engine reported generating, over the wall time Maximus measured.

        The numerator is the engine's own count and the denominator is this process's clock,
        which is why the frame says ``measured_by: "maximus"``: it is a rate Maximus computed,
        not a rate the engine published.
        """
        tokens = self.completion_tokens
        if not tokens or self.duration_s <= 0:
            return None
        return round(tokens / self.duration_s, 1)

    @property
    def prefill_tok_s(self) -> float | None:
        """Prompt tokens over the time to the first token — a prefill rate in the same sense."""
        tokens = self.prompt_tokens
        if not tokens or self.first_token_ms is None or self.first_token_ms <= 0:
            return None
        return round(tokens / (self.first_token_ms / 1000), 1)


def _model_list(response: httpx.Response) -> list[ModelInfo]:
    """``GET /models`` bodies, including the ones where ``data`` is missing or null.

    The null case is not hypothetical: measured on this machine on 2026-10-18, Ollama 0.34.4
    with nothing pulled answers ``GET /v1/models`` with ``{"object": "list", "data": null}`` —
    a ``null`` where the OpenAI contract promises an array.
    """
    data = json_or_empty(response).get("data") or []
    models: list[ModelInfo] = []
    if not isinstance(data, list):
        return models
    for row in data:
        if not isinstance(row, dict):
            continue
        model_id = row.get("id") or row.get("name")
        if isinstance(model_id, str) and model_id:
            models.append(ModelInfo(id=model_id))
    return models


def _ms(started: float) -> float:
    return round((monotonic() - started) * 1000, 1)
