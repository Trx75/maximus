"""Anthropic's Messages API — the cloud engine in the picker.

The wire shape here is not the OpenAI shape the other providers speak: the system prompt is
a top-level field rather than a role, a tool result is a content block on a *user* turn
rather than its own role, and the stream is a sequence of named events rather than one
repeating delta object. All of that is conversion, not new machinery — the SSE reader, the
error-body reader and the tool-call validator are the shared ones from ``wire.py``.

Nothing here was measured against api.anthropic.com: this machine has no Anthropic
credential, and spending the person's budget to prove a parser works is not how the rest of
this suite is built. The behaviour below is pinned by ``tests/test_llm_anthropic.py``
against ``respx`` mocks whose bodies are copied from Anthropic's documented stream events.
Every vendor constraint this build has not seen first-hand — the ``thinking`` budget
mapping, the ``temperature: 1`` rule, the 1024 minimum — is marked as the documented shape
rather than a measurement.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncGenerator, Mapping, Sequence
from time import monotonic
from typing import Any

import httpx

from .types import (
    ContentDelta,
    FinishReason,
    GenerationParams,
    HealthSnapshot,
    MalformedToolCall,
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
    error_detail,
    finalize_tool_calls,
    iter_sse,
    json_or_empty,
    retry_wait_s,
    retryable_status,
    safe_url,
)

_RETRY_BACKOFF_S = 0.6

#: The API version this client speaks. Anthropic versions the whole API rather than the
#: endpoints, and a request without this header is refused (documented, not measured here).
ANTHROPIC_VERSION = "2023-06-01"

log = logging.getLogger("maximus.llm")

#: Anthropic's ``stop_reason`` onto our ``FinishReason``. ``stop_sequence`` has no internal
#: equivalent, so it lands on ``error`` rather than being laundered into ``stop`` — the same
#: rule ``map_finish`` applies to OpenAI-shaped names: a value we do not model is reported,
#: not guessed at.
_STOP_REASONS: dict[str, FinishReason] = {
    "end_turn": "stop",
    "max_tokens": "length",
    "stop_sequence": "error",
    "tool_use": "tool_calls",
}

#: ``reasoning_effort`` onto a documented ``thinking.budget_tokens`` figure. Anthropic has
#: no effort parameter on the models this mapping targets; it takes an explicit token
#: budget, so the picker's three words are scaled onto one. Documented shape, not measured
#: here — no Anthropic credential was used by this build.
_THINKING_BUDGETS: dict[str, int] = {"low": 1024, "medium": 4096, "high": 16384}

#: Documented floor for a thinking budget, and the reason a small ``max_tokens`` gets no
#: thinking block at all rather than a request built to be refused.
_MIN_THINKING_BUDGET = 1024

#: Room left for the answer once a thinking budget is taken. Documented on the same page as the
#: floor: thinking tokens count toward ``max_tokens``, so a budget that only satisfies
#: ``budget < max_tokens`` can legally leave one token for the reply — a request that is
#: accepted and then answers with nothing. The bound this client honours is the practical one.
_MIN_ANSWER_ROOM = 1024


class AnthropicProvider:
    """Async client for Anthropic's ``POST /messages``."""

    #: What ``settings.describe`` and the performance panel call this engine. A subclass sets
    #: it; the panel prints it, so it has to be the word the person chose in the picker.
    engine_name = "anthropic"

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
        headers = {
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        if api_key:
            headers["x-api-key"] = api_key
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
        Never raises: unreachable is a state, not a crash.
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

        No HTTP here, deliberately. The poll loop runs every couple of seconds (ADR-044),
        and a provider that answered it with a request would be billing the person for a
        gauge. Anthropic exposes no metrics endpoint at all, so the numbers below come from
        the last turn this process ran; the frame says ``measured_by: "maximus"`` so the
        panel can label them as that rather than letting them read like the engine's own
        instrument panel.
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

        return PerfSnapshot(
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
        # Remembered, so the discovery is one request per client and not one per turn. This one
        # costs an authenticated call, which is a further reason not to make it per turn; a patch
        # to any engine field rebuilds the client and reads the list again.
        self._model = models[0].id
        return self._model

    # ---------------------------------------------------------------------- streaming

    async def stream(
        self, messages: list[Message], params: GenerationParams
    ) -> AsyncGenerator[StreamEvent]:
        # `model` is a required field of this API and `llm.model` is empty by default meaning
        # "discover", so ask the engine rather than sending an id of nothing. Same reason as
        # ``ollama.py``'s comment on the same line.
        model = params.model or self._model or await self.resolve_model()
        # Conversion first, before any socket opens: an outgoing tool call whose arguments
        # do not parse raises here rather than being sent half-formed.
        system, converted = _convert_messages(messages)
        body = self._request_body(converted, system, params, model)
        attempt = 0

        while True:
            emitted = False
            started = monotonic()
            first_token_ms: float | None = None
            try:
                async with self._client.stream("POST", "/messages", json=body) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        detail = error_detail(response)
                        self._last_failure = f"http_{response.status_code}"
                        retryable = retryable_status(response.status_code)
                        # Anthropic answers 429 for both the per-minute and the per-day limits,
                        # and says when to come back. Retrying that here, once or twice, is what
                        # keeps a rate limit from becoming a failed turn in front of a person who
                        # is mid-conversation.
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
                    stop_reason: str | None = None
                    raw_usage: dict[str, Any] = {}
                    tool_slots: dict[int, dict[str, str]] = {}
                    completed_calls = 0
                    # Either of these is the API saying it finished writing; see the check after
                    # the loop.
                    said_stop = False
                    # A third way the stream can end: the OpenAI sentinel, from a gateway that
                    # speaks Anthropic's events and closes with the only ending it knows.
                    closed_by_sentinel = False

                    # The event name rides on the ``event:`` line, which ``iter_sse``
                    # ignores; Anthropic repeats it inside the payload as ``type``, and that
                    # is what this dispatch reads.
                    async for event in iter_sse(response.aiter_lines()):
                        if event is DONE_CHUNK:
                            # Recognised by identity, exactly as ``openai.py`` and ``strata.py``
                            # recognise it. Before this the sentinel fell into the "not modelled"
                            # arm, the loop ended with neither stop signal on record, and the
                            # check below called a complete answer a truncated one (the audit's
                            # anthropic.py:365 finding) — refusing, and retrying, a stream the
                            # server had explicitly finished writing.
                            closed_by_sentinel = True
                            continue
                        etype = event.get("type")

                        if etype == "message_start":
                            message = _mapping(event.get("message"))
                            request_id = message.get("id") or request_id
                            raw_usage.update(_mapping(message.get("usage")))
                        elif etype == "content_block_start":
                            block = _mapping(event.get("content_block"))
                            if block.get("type") == "tool_use":
                                # The slot shape ``collect_tool_fragment`` builds for the
                                # OpenAI dialect, so ``finalize_tool_calls`` validates the
                                # reassembled call here too — one validator, not two.
                                index = int(event.get("index") or 0)
                                tool_slots[index] = {
                                    "id": str(block.get("id") or ""),
                                    "name": str(block.get("name") or ""),
                                    "arguments": "",
                                }
                                emitted = True
                        elif etype == "content_block_delta":
                            delta = _mapping(event.get("delta"))
                            dtype = delta.get("type")
                            if dtype == "text_delta":
                                text = delta.get("text")
                                if isinstance(text, str) and text:
                                    if first_token_ms is None:
                                        first_token_ms = _ms(started)
                                    emitted = True
                                    yield ContentDelta(text=text)
                            elif dtype == "thinking_delta":
                                # The private chain of thought. Tagged as reasoning so it
                                # can never reach the transcript (ADR-004), whatever the
                                # engine calls it. It still counts as a generated token:
                                # prefill ends at the first one, thinking or not.
                                thinking = delta.get("thinking")
                                if isinstance(thinking, str) and thinking:
                                    if first_token_ms is None:
                                        first_token_ms = _ms(started)
                                    emitted = True
                                    yield ReasoningDelta(text=thinking)
                            elif dtype == "input_json_delta":
                                index = int(event.get("index") or 0)
                                # ``setdefault`` and not ``get``. A stream that sends a tool
                                # block's argument deltas without ever sending that block's
                                # start — what a gateway that drops ``content_block_start``
                                # hands back — would otherwise lose every argument byte, and
                                # then lose the call itself at ``content_block_stop``, where a
                                # slot that was never made pops as ``None``: the model asked
                                # for a tool and the turn ends with no tool call and no word
                                # about it. Accumulating instead means the call reaches
                                # ``finalize_tool_calls`` with no name, which is where this
                                # build reports a call it cannot parse rather than guessing.
                                slot = tool_slots.setdefault(
                                    index, {"id": "", "name": "", "arguments": ""}
                                )
                                slot["arguments"] += str(delta.get("partial_json") or "")
                            # signature_delta signs a thinking block this client never
                            # shows; there is nothing to do with it.
                        elif etype == "content_block_stop":
                            index = int(event.get("index") or 0)
                            finished = tool_slots.pop(index, None)
                            if finished is not None:
                                # Only now is the call complete: the accumulated JSON is
                                # parsed, and an unparseable blob raises with the raw text
                                # attached rather than being executed on a guess.
                                for call in finalize_tool_calls({index: finished}):
                                    completed_calls += 1
                                    yield ToolCallReady(call=call)
                        elif etype == "message_delta":
                            delta = _mapping(event.get("delta"))
                            if delta.get("stop_reason"):
                                stop_reason = str(delta["stop_reason"])
                            raw_usage.update(_mapping(event.get("usage")))
                        elif etype == "message_stop":
                            said_stop = True
                        elif etype == "error":
                            err = _mapping(event.get("error"))
                            detail = str(err.get("message") or err.get("type") or "stream error")
                            self._last_failure = "stream_error"
                            raise ProviderError(
                                "stream_error", detail[:MAX_ERROR_BODY], retryable=False
                            )
                        # ping and anything not modelled: nothing to emit.

                    if not said_stop and stop_reason is None and closed_by_sentinel:
                        # The gateway closed the stream with its own word, in another dialect's
                        # vocabulary. The answer stands, ended exactly as this reader already ends
                        # a ``message_stop`` that arrived without a ``stop_reason``
                        # (``_finish_reason`` answers ``stop`` for that pair), and the crossing
                        # is logged rather than hidden, because a stream that ends this way is
                        # worth being able to find in a log after the fact. The tool-slot check
                        # below still refuses a call whose JSON never arrived whole.
                        log.warning(
                            "anthropic: the stream closed on the OpenAI [DONE] sentinel with no "
                            "message_stop and no stop reason — taken as the server's own ending, "
                            "not as a truncation"
                        )
                    if not said_stop and stop_reason is None and not closed_by_sentinel:
                        # This API closes a stream it finished writing with ``message_stop``, and
                        # names why it stopped in the ``message_delta`` just before it. Neither
                        # arrived, and no sentinel said the stream was done either, so the socket
                        # did. Half an answer reported as a finished one gets stored as the
                        # assistant's reply.
                        self._last_failure = "stream truncated"
                        raise ProviderError(
                            "stream_truncated",
                            "the stream ended without a message_stop or a stop reason — a "
                            "truncated stream is not a finished answer",
                            retryable=not emitted,
                        )
                    if tool_slots:
                        # The blocks still open when the stream ended are blocks this API only
                        # closes with ``content_block_stop``. A tool call whose JSON was cut short
                        # is not a call this client can run, and reassembling it would raise
                        # ``MalformedToolCall`` for what is a stopped stream or a spent budget.
                        log.warning(
                            "the stream ended with %d tool-use block(s) never closed",
                            len(tool_slots),
                        )

                    ended = monotonic()
                    usage = _usage_from(raw_usage) if raw_usage else None
                    self._last = _LastRequest.from_stream(
                        started=started,
                        ended=ended,
                        first_token_ms=first_token_ms,
                        usage=usage,
                    )
                    self._last_failure = None
                    yield StreamEnd(
                        finish_reason=_finish_reason(stop_reason, completed_calls > 0),
                        usage=usage,
                        request_id=request_id,
                    )
                    return

            except ProviderError:
                raise
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                endpoint = safe_url(self.base_url)
                self._last_failure = f"cannot reach {endpoint}"
                # Nothing was produced yet, so a retry cannot duplicate output.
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
        self,
        messages: list[dict[str, Any]],
        system: str | None,
        params: GenerationParams,
        model: str,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            # Required by this API — there is no server-side default to fall back to;
            # omitting it is a 400. So it is always sent, whatever the caller left unset.
            "max_tokens": params.max_tokens,
            "stream": True,
        }
        if system:
            body["system"] = system
        budget = _thinking_budget(params.reasoning_effort, params.max_tokens)
        if params.tools and budget is not None:
            # A11, 2026-11-12 audit: the documented protocol makes a tool round carry the signed
            # thinking blocks its own previous assistant turn produced, and this build's
            # conversation model cannot hand them back — a thinking block reaches the history only
            # as a ``ReasoningDelta`` that paints a panel and is then dropped (ADR-004's model is
            # where the replay would live, and that change is recorded as owed, not done). A call
            # that asked for thinking AND sent tools was therefore built to be refused on the one
            # round this suite has never run against the real API. Asking is off while tools ride;
            # the picker's effort is reported rather than silently dropped, and the temperature
            # below goes back to the picker's own, which the thinking rule is the only thing that
            # ever refused it.
            log.info(
                "anthropic: reasoning_effort=%s is not asked for on this call: it carries tools, "
                "and this build does not replay signed thinking blocks into the follow-up request "
                "the documented protocol expects there (A11) — thinking stays off on tool rounds",
                params.reasoning_effort,
            )
            budget = None
        if budget is not None:
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
            # Documented shape, not measured here: this API rejects any temperature other
            # than 1 while thinking is on, so the picker's temperature is not sent on this
            # path — and neither is top_p, which the same documented rule refuses.
            body["temperature"] = 1
        else:
            body["temperature"] = params.temperature
            if params.top_p is not None:
                body["top_p"] = params.top_p
        if params.stop:
            body["stop_sequences"] = params.stop
        if params.tools:
            body["tools"] = [_tool_definition(tool) for tool in params.tools]
        return body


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

        The numerator is Anthropic's own ``output_tokens`` and the denominator is this
        process's clock: the rate is computed by Maximus, not published by the engine, which
        is why the frame says ``measured_by: "maximus"``.
        """
        tokens = self.completion_tokens
        if not tokens or self.duration_s <= 0:
            return None
        return round(tokens / self.duration_s, 1)

    @property
    def prefill_tok_s(self) -> float | None:
        """Prompt tokens over the time to the first generated token — a prefill rate in the
        same sense: Anthropic's count over Maximus's clock."""
        tokens = self.prompt_tokens
        if not tokens or self.first_token_ms is None or self.first_token_ms <= 0:
            return None
        return round(tokens / (self.first_token_ms / 1000), 1)


# ------------------------------------------------------------------- request conversion


def _convert_messages(messages: Sequence[Message]) -> tuple[str | None, list[dict[str, Any]]]:
    """The internal ``Message`` list onto Anthropic's ``system`` + ``messages`` pair.

    Three shape differences force this: system is a top-level string rather than a role; a
    tool result is a ``tool_result`` block on a *user* turn rather than its own role; and
    assistant tool calls are ``tool_use`` content blocks whose ``input`` is an object, so
    the JSON string the internal shape carries is parsed here — a call whose arguments do
    not parse raises rather than being sent half-formed, the same rule the stream side
    applies.
    """
    system_parts: list[str] = []
    turns: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "system":
            if message.content:
                system_parts.append(message.content)
            continue
        if message.role == "tool":
            turns.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": message.tool_call_id or "",
                            "content": message.content or "",
                        }
                    ],
                }
            )
            continue
        blocks: list[dict[str, Any]] = []
        # Pictures first on this turn (ADR-152): this API documents images "before the text you
        # want to discuss" as the arrangement that gets read with the text rather than after it,
        # and the base64 ``source`` object is this dialect's spelling of the same
        # ``MessageImage`` the OpenAI-shaped adapters turn into a data URL.
        for image in message.images or []:
            blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": image.media_type,
                        "data": image.data,
                    },
                }
            )
        if message.content:
            blocks.append({"type": "text", "text": message.content})
        for call in message.tool_calls or []:
            blocks.append(_tool_use_block(call))
        if blocks:
            turns.append({"role": message.role, "content": blocks})
    # Anthropic requires alternating user/assistant turns (documented), so a history that
    # repeats a role is folded into one turn instead of sent as two. This application
    # legitimately produces that shape: a tool result and the user's next message both land
    # on the user side, and sending them as two turns would be a 400 on a valid transcript.
    merged: list[dict[str, Any]] = []
    for turn in turns:
        if merged and merged[-1]["role"] == turn["role"]:
            merged[-1]["content"].extend(turn["content"])
        else:
            merged.append(turn)
    system = "\n\n".join(system_parts) if system_parts else None
    return system, merged


def _tool_use_block(call: Mapping[str, Any]) -> dict[str, Any]:
    """One OpenAI-shaped ``tool_calls`` entry onto a ``tool_use`` content block."""
    function = call.get("function")
    if not isinstance(function, Mapping):
        raise MalformedToolCall(f"tool call {call.get('id')!r} carries no function", raw=str(call))
    name = function.get("name")
    if not isinstance(name, str) or not name:
        raise MalformedToolCall("tool call has no name", raw=str(call))
    raw = function.get("arguments") or ""
    if isinstance(raw, str) and raw.strip():
        try:
            arguments = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise MalformedToolCall(
                f"tool call {name!r} has invalid JSON arguments: {exc}", raw=raw
            ) from exc
        if not isinstance(arguments, dict):
            raise MalformedToolCall(f"tool call {name!r} arguments are not an object", raw=raw)
    else:
        arguments = {}
    return {
        "type": "tool_use",
        "id": str(call.get("id") or f"toolu_{name}"),
        "name": name,
        "input": arguments,
    }


def _tool_definition(tool: Mapping[str, Any]) -> dict[str, Any]:
    """An OpenAI-shaped tool definition onto Anthropic's.

    The tool registry speaks the OpenAI shape, so the conversion sits at this boundary:
    ``function.parameters`` becomes ``input_schema``, and the ``type: "function"`` wrapper
    has no counterpart and is dropped.
    """
    raw_function = tool.get("function")
    function: Mapping[str, Any] = raw_function if isinstance(raw_function, Mapping) else tool
    definition: dict[str, Any] = {
        "name": str(function.get("name") or ""),
        "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
    }
    description = function.get("description")
    if isinstance(description, str) and description:
        definition["description"] = description
    return definition


def _thinking_budget(effort: str | None, max_tokens: int) -> int | None:
    """Scale the picker's effort onto a documented budget; ``None`` means send no thinking.

    Two bounds, and only the first one is enforced by the server. The documented pair is
    ``budget >= 1024`` and ``budget < max_tokens``; the second is satisfied by ``max_tokens - 1``,
    which is a request the API accepts and then answers with nothing, because thinking tokens
    count toward ``max_tokens``. That is not a hypothetical: with the then-shipped default
    ``llm.max_tokens = 8192`` (config.py — 32768 since ADR-175) and the picker on ``high``, the old
    ``min(base, max_tokens - 1)`` produced a budget of 8191 — legal, and leaving one token for
    the reply. So this client also reserves ``_MIN_ANSWER_ROOM`` for the answer, and when even
    that leaves less than the documented floor, the honest answer is no thinking block at all.
    """
    if not effort or effort in ("auto", "none"):
        return None
    base = _THINKING_BUDGETS.get(effort)
    if base is None:
        return None  # an effort this mapping does not know: send nothing rather than guess
    budget = min(base, max_tokens - _MIN_ANSWER_ROOM)
    return budget if budget >= _MIN_THINKING_BUDGET else None


# ------------------------------------------------------------------- response decoding


def _finish_reason(stop_reason: str | None, had_tool_calls: bool) -> FinishReason:
    """Anthropic's ``stop_reason`` onto our ``FinishReason``.

    An unrecognised value is ``error``, never a guess — the rule ``map_finish`` applies to
    OpenAI-shaped names, applied here to Anthropic's own names.
    """
    if stop_reason is None:
        return "tool_calls" if had_tool_calls else "stop"
    return _STOP_REASONS.get(stop_reason, "error")


def _usage_from(raw: Mapping[str, Any]) -> Usage:
    """Anthropic's usage onto ours.

    ``input_tokens`` counts only the uncached part of the prompt, and both cache sides are
    reported beside it — ``cache_read_input_tokens`` for the part served from the cache and
    ``cache_creation_input_tokens`` for the part this request wrote into it. The internal prompt
    figure adds both back: the panel's context number is the whole prompt, not just the part
    billed at full rate. Both are documented fields of this API's usage object; the add-back of
    the write side is arithmetic on that documented shape rather than a number measured here.

    The add-back does not require ``input_tokens`` to be present. A gateway that reports only
    the cache side — every prompt token served from cache, and the uncached count omitted
    because it was zero — still says how big the prompt was, and dropping that number made
    the panel show a context of zero for the one turn shape where the whole prompt was a
    cache read.
    """
    prompt = _int(raw, "input_tokens")
    cached = _int(raw, "cache_read_input_tokens") or 0
    written = _int(raw, "cache_creation_input_tokens") or 0
    if cached or written:
        outside_input = cached + written
        prompt = outside_input if prompt is None else prompt + outside_input
    completion = _int(raw, "output_tokens")
    total: int | None = None
    if prompt is not None or completion is not None:
        total = (prompt or 0) + (completion or 0)
    return Usage(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)


def _model_list(response: httpx.Response) -> list[ModelInfo]:
    """``GET /models`` — ``{"data": [{"id", "display_name", "created"}]}``.

    ``display_name`` and ``created`` are read past on purpose: ``ModelInfo`` has no field for
    either, and inventing one to carry a label would put a name where the runtime expects an
    id.
    """
    data = json_or_empty(response).get("data") or []
    models: list[ModelInfo] = []
    if not isinstance(data, list):
        return models
    for row in data:
        if not isinstance(row, dict):
            continue
        model_id = row.get("id")
        if isinstance(model_id, str) and model_id:
            models.append(ModelInfo(id=model_id))
    return models


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _int(source: Mapping[str, Any], key: str) -> int | None:
    value = source.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return int(value)


def _ms(started: float) -> float:
    return round((monotonic() - started) * 1000, 1)
