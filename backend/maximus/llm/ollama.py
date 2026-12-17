"""Ollama — the native ``/api/*`` dialect, not its ``/v1`` compatibility layer.

Measured on this machine against the Ollama 0.34.4 actually running here on 2026-10-18,
with no models pulled — and those measurements are what decided the dialect. The ``/v1``
layer exists, but measured ``GET /v1/models`` answers ``{"object": "list", "data": null}``:
a ``null`` where the OpenAI contract promises an array, on the cheapest call it has. The
native endpoints answer cleanly, and they are where ``/api/ps`` lives — the only place this
engine will say anything about VRAM. The measurements, in full:

* ``GET /api/version`` → ``{"version": "0.34.4"}``;
* ``GET /api/tags`` → ``{"models": []}`` and ``GET /api/ps`` → ``{"models": []}``;
* ``GET /metrics`` → 404 ``page not found`` — the engine exposes no instrument panel, and
  the performance frame has to say that rather than pretend one exists;
* ``POST /api/chat`` with a missing model → ``{"error": "model 'nope-not-here' not found"}``
  — a bare string — while the same failure on ``POST /v1/chat/completions`` arrives as
  ``{"error": {"message": ..., "type": "not_found_error", "param": null, "code": null}}``.
  One server, two shapes; ``wire.error_detail`` reads both;
* ``GET /api/show`` → ``{"error": "model 'nope-not-here:latest' not found"}``.

Because no model is pulled here, the ``/api/chat`` **stream** could not be measured live.
Everything this module says about stream lines — ``message.content``, ``message.thinking``,
complete ``message.tool_calls``, the ``done`` line carrying ``eval_count`` and
``eval_duration`` — is the documented shape, pinned by ``tests/test_llm_ollama.py`` against
``respx`` mocks, and is labelled as that rather than as a measurement.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, Mapping
from time import monotonic
from typing import Any

import httpx

from .types import (
    ContentDelta,
    GenerationParams,
    HealthSnapshot,
    MalformedToolCall,
    Message,
    MetricGroup,
    ModelInfo,
    PerfSnapshot,
    ProviderError,
    ProviderUnavailable,
    ReasoningDelta,
    StreamEnd,
    StreamEvent,
    ToolCall,
    ToolCallReady,
    Usage,
)
from .wire import (
    MAX_ERROR_BODY,
    error_detail,
    iter_ndjson,
    json_or_empty,
    map_finish,
    retry_wait_s,
    retryable_status,
    safe_url,
)

_RETRY_BACKOFF_S = 0.6
_GIB = 1024**3


class OllamaProvider:
    """Async client for an Ollama server's native ``/api/*`` endpoints."""

    #: What ``settings.describe`` and the performance panel call this engine. A subclass sets
    #: it; the panel prints it, so it has to be the word the person chose in the picker.
    engine_name = "ollama"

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
        # Ollama itself needs no key, but a reverse proxy in front of it may: a configured
        # key is sent as a bearer token rather than dropped.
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
        # The version ``health()`` read, if any — the only version this class ever learns,
        # since the metrics path does not re-read it.
        self._version: str | None = None

    # ----------------------------------------------------------------------- health

    async def health(self) -> HealthSnapshot:
        """``GET /api/version`` and ``GET /api/tags`` together. Never raises: unreachable
        is a state, not a crash.

        Measured on 2026-10-18: ``/api/version`` answers ``{"version": "0.34.4"}`` and
        ``/api/tags`` answers ``{"models": []}`` with nothing pulled. ``/api/ps`` is read
        alongside them — measured here as ``{"models": []}`` too — and when it answers, its
        list is what ``loaded`` reports; when it does not, ``loaded`` stays ``None``, which
        is "the engine did not say" and not "nothing is loaded".
        """
        started = monotonic()
        try:
            version_res, tags_res, ps_res = await asyncio.gather(
                self._client.get("/api/version"),
                self._client.get("/api/tags"),
                self._client.get("/api/ps"),
                return_exceptions=True,
            )
        except httpx.HTTPError as exc:  # pragma: no cover - gather returns, rarely raises
            return HealthSnapshot(reachable=False, detail=type(exc).__name__)

        if isinstance(version_res, BaseException) or version_res.status_code != 200:
            return HealthSnapshot(
                reachable=False, latency_ms=_ms(started), detail=_reason(version_res)
            )

        self._version = _str(json_or_empty(version_res), "version")
        tags = _tags(tags_res) if not isinstance(tags_res, BaseException) else []
        loaded: bool | None = None
        if not isinstance(ps_res, BaseException) and ps_res.status_code == 200:
            loaded = bool(_mapping_list(json_or_empty(ps_res).get("models")))

        return HealthSnapshot(
            reachable=True,
            loaded=loaded,
            model=self._model or (tags[0].id if tags else None),
            version=self._version,
            latency_ms=_ms(started),
            detail=f"{len(tags)} model(s) listed" if tags else None,
        )

    async def metrics(self) -> PerfSnapshot:
        """What this engine will say about itself — almost nothing — said honestly.

        Measured on 2026-10-18: ``GET /metrics`` answers 404 ``page not found``; Ollama does
        not expose it. So no request is made here for the rates: they come from the engine's
        own ``eval_duration`` / ``prompt_eval_duration`` on the last request this process
        ran. That is still an engine measurement — the denominators are the engine's own
        nanoseconds, not this process's wall clock as in ``openai.py`` — which is why the
        frame says ``measured_by: "engine"``. ``GET /api/ps`` *is* read, once and never
        raising, because it is the one place this engine will say anything about VRAM.

        ``capabilities`` lists only the groups the frame actually fills, because the panel
        hides cards based on that list: naming ``"gpu"`` without a ``size_vram`` figure
        behind it would draw an empty card and let it read as a measurement.
        """
        ps_answered, loaded_name, loaded_vram_gib = await self._loaded_model()
        last = self._last

        if last is None:
            if loaded_name is None:
                return PerfSnapshot(
                    # Nothing of ours to report and nothing resident: reachability is only
                    # what the absence of a failure so far can support — and if /api/ps did
                    # not answer either, nothing at all could be read, which is unreachable.
                    reachable=ps_answered and self._last_failure is None,
                    detail=self._last_failure
                    or "this engine exposes no /metrics, and no request has run yet",
                    capabilities=(),
                    measured_by="engine",
                    provider=self.engine_name,
                )
            # A model is resident even though this process has not generated with it yet —
            # the engine's own words, and the only group it can fill right now.
            groups: list[MetricGroup] = ["gpu"] if loaded_vram_gib is not None else []
            return PerfSnapshot(
                reachable=True,
                detail="no request has run yet; the engine reports a model resident",
                model=loaded_name,
                vram_used_gib=loaded_vram_gib,
                capabilities=tuple(groups),
                measured_by="engine",
                provider=self.engine_name,
            )

        groups = ["rates", "context"]
        if loaded_vram_gib is not None:
            # Only when /api/ps really returned a size_vram figure.
            groups.append("gpu")
        return PerfSnapshot(
            reachable=True,
            detail=(
                "rates from the engine's own per-request durations; "
                "this engine exposes no /metrics"
            ),
            model=loaded_name or last.model,
            version=self._version,
            decode_tok_s=last.decode_tok_s,
            prefill_tok_s=last.prefill_tok_s,
            last_decode_tok_s=last.decode_tok_s,
            vram_used_gib=loaded_vram_gib,
            context_used=last.prompt_tokens,
            capabilities=tuple(groups),
            measured_by="engine",
            provider=self.engine_name,
        )

    async def _loaded_model(self) -> tuple[bool, str | None, float | None]:
        """``GET /api/ps``, cheaply and never raising: ``(answered, name, size_vram_gib)``.

        The one read ``metrics()`` makes, because it is the only place this engine says
        anything about VRAM. Measured with nothing loaded: ``{"models": []}``. The loaded
        entry's fields (``name``, ``size_vram`` in bytes) are the documented shape, not
        measured here — no model is pulled on this machine.
        """
        try:
            res = await self._client.get("/api/ps")
        except httpx.HTTPError:
            return False, None, None
        if res.status_code != 200:
            return False, None, None
        models = _mapping_list(json_or_empty(res).get("models"))
        if not models:
            return True, None, None
        first = models[0]
        return True, _str(first, "name"), _gib(first, "size_vram")

    # ------------------------------------------------------------------- discovery

    async def list_models(self) -> list[ModelInfo]:
        """``GET /api/tags`` → ``{"models": [{"name", "model", "size", "details"}]}``.

        ``context`` stays ``None``: the ``details`` object carries ``family``,
        ``parameter_size`` and ``quantization_level`` — none of which is a context length —
        and inventing one from a parameter count would put a made-up number in the model
        picker. (Documented shape; measured here only in its empty form, ``{"models": []}``.)
        """
        try:
            res = await self._client.get("/api/tags")
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"model discovery failed: {type(exc).__name__}") from exc
        if res.status_code != 200:
            raise ProviderUnavailable(f"model discovery failed: {error_detail(res)}")
        return _tags(res)

    async def resolve_model(self) -> str:
        """Never assume the model id: a configured value wins, otherwise ask the server."""
        if self._model:
            return self._model
        models = await self.list_models()
        if not models:
            # The measured state of this machine: /api/tags answers {"models": []}. The
            # honest sentence for that is not "no model is served" but "nothing has been
            # pulled" — the engine works, it just has nothing in it.
            raise ProviderUnavailable("this engine lists no models — nothing has been pulled")
        # Remembered, the way Strata's provider remembers the loaded model. The alternative is a
        # model-list request in front of every turn. A patch to any engine field rebuilds this
        # client, so a model pulled after that is found again without a restart.
        self._model = models[0].id
        return self._model

    # ---------------------------------------------------------------------- streaming

    async def stream(
        self, messages: list[Message], params: GenerationParams
    ) -> AsyncGenerator[StreamEvent]:
        # Asked for, never assumed empty. The engine probe's first run measured this body going
        # out as `model: ""` on a default install — `llm.model` is empty by default, meaning
        # "discover" (config.py), and nothing was discovering it. An empty id is not a model this
        # engine can load, so the turn would have failed at the server with a sentence about a
        # model called nothing.
        model = params.model or self._model or await self.resolve_model()
        body = self._request_body(messages, params, model)
        attempt = 0

        while True:
            emitted = False
            try:
                async with self._client.stream("POST", "/api/chat", json=body) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        detail = error_detail(response)
                        # Measured on 2026-10-18: a missing model answers 404 with the bare
                        # string {"error": "model 'nope-not-here' not found"} — error_detail
                        # reads that shape, so the sentence the person sees is the server's.
                        self._last_failure = f"http_{response.status_code}"
                        retryable = retryable_status(response.status_code)
                        # A 429 here is a proxy in front of Ollama, and a 5xx is usually the
                        # server mid-load of the very model this request named — the one case
                        # where asking again a moment later is the whole fix.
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

                    done = False
                    finish_reason: str | None = None
                    usage: Usage | None = None
                    had_tool_calls = False
                    call_index = 0

                    async for line in iter_ndjson(response.aiter_lines()):
                        if line.get("error"):
                            # Ollama can fail mid-generation (an unload race, say) and say
                            # so inside the stream rather than with a status code.
                            self._last_failure = "stream_error"
                            raise ProviderError(
                                "stream_error",
                                str(line["error"])[:MAX_ERROR_BODY],
                                retryable=False,
                            )

                        message = _mapping(line.get("message"))
                        content = message.get("content")
                        if isinstance(content, str) and content:
                            emitted = True
                            yield ContentDelta(text=content)
                        for key in ("thinking", "reasoning"):
                            thinking = message.get(key)
                            if isinstance(thinking, str) and thinking:
                                # Tagged as reasoning so it can never reach the transcript
                                # (ADR-004), whichever of the two names this build uses.
                                emitted = True
                                yield ReasoningDelta(text=thinking)
                        for raw_call in message.get("tool_calls") or []:
                            emitted = True
                            had_tool_calls = True
                            # Counted across the whole stream and not per line. This wire delivers
                            # one complete call per line, so a per-line index restarts and a model
                            # that answers with one call on each of two lines gets the same
                            # synthesised id twice — and the runtime keys tool results by id.
                            yield ToolCallReady(call=_validated_tool_call(raw_call, call_index))
                            call_index += 1

                        if line.get("done"):
                            # The final line, documented (not measured here — no model is
                            # pulled): done plus done_reason, and the engine's own counters
                            # and nanoseconds. The rates metrics() shows are derived from
                            # these, which is why they are the engine's and not our clock's.
                            done = True
                            reason = line.get("done_reason")
                            finish_reason = reason if isinstance(reason, str) else None
                            usage = _usage_from_done(line)
                            self._last = _LastRequest(
                                model=model,
                                usage=usage,
                                eval_duration_ns=_int(line, "eval_duration"),
                                prompt_eval_duration_ns=_int(line, "prompt_eval_duration"),
                            )

                    if not done:
                        # This wire has no [DONE] sentinel: the object carrying done: true
                        # is the last one, so a stream that ends without one was cut off.
                        # Half an answer reported as a finished one is what this refuses.
                        self._last_failure = "stream truncated"
                        raise ProviderError(
                            "stream_truncated",
                            "the stream ended without a done marker — a truncated stream "
                            "is not a finished answer",
                            retryable=not emitted,
                        )

                    self._last_failure = None
                    yield StreamEnd(
                        finish_reason=map_finish(finish_reason, had_tool_calls),
                        usage=usage,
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
                raise ProviderUnavailable(
                    f"transport failure: {type(exc).__name__}"
                ) from exc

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
        options: dict[str, Any] = {
            "temperature": params.temperature,
            # Ollama's name for the generation budget. Documented shape, not measured here.
            "num_predict": params.max_tokens,
        }
        if params.top_p is not None:
            options["top_p"] = params.top_p
        if params.stop:
            options["stop"] = params.stop
        body: dict[str, Any] = {
            "model": model,
            "messages": [_request_message(m) for m in messages],
            "stream": True,
            "options": options,
        }
        think = _think_flag(params.reasoning_effort)
        if think is not None:
            body["think"] = think
        if params.tools:
            body["tools"] = params.tools
        return body


class _LastRequest:
    """One request's counters and the engine's own durations for them.

    Unlike the OpenAI path, the denominator here is the engine's measurement and not this
    process's wall clock: the ``done`` line carries ``eval_duration`` and
    ``prompt_eval_duration`` in nanoseconds for the request it just served, so the rates
    below are the engine's own and the frame can say ``measured_by: "engine"``.
    """

    def __init__(
        self,
        *,
        model: str,
        usage: Usage | None,
        eval_duration_ns: int | None,
        prompt_eval_duration_ns: int | None,
    ) -> None:
        self.model = model
        self.usage = usage
        self.eval_duration_ns = eval_duration_ns
        self.prompt_eval_duration_ns = prompt_eval_duration_ns

    @property
    def prompt_tokens(self) -> int | None:
        return self.usage.prompt_tokens if self.usage else None

    @property
    def completion_tokens(self) -> int | None:
        return self.usage.completion_tokens if self.usage else None

    @property
    def decode_tok_s(self) -> float | None:
        return _rate(self.completion_tokens, self.eval_duration_ns)

    @property
    def prefill_tok_s(self) -> float | None:
        return _rate(self.prompt_tokens, self.prompt_eval_duration_ns)


def _rate(tokens: int | None, duration_ns: int | None) -> float | None:
    """Tokens over the engine's own nanoseconds. Absent on either side is absent, not zero."""
    if not tokens or not duration_ns or duration_ns <= 0:
        return None
    return round(tokens / (duration_ns / 1_000_000_000), 1)


def _usage_from_done(line: Mapping[str, Any]) -> Usage:
    """The ``done`` line's counters onto ``Usage``.

    ``eval_count`` / ``prompt_eval_count`` are the engine's own token counts for the request
    it just served — the only token accounting this dialect offers. Documented shape, not
    measured here.
    """
    prompt = _int(line, "prompt_eval_count")
    completion = _int(line, "eval_count")
    total: int | None = None
    if prompt is not None or completion is not None:
        total = (prompt or 0) + (completion or 0)
    return Usage(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)


def _request_message(message: Message) -> dict[str, Any]:
    """One internal message onto this API's message object.

    The transcript is OpenAI-shaped all the way to this boundary (``types.Message``), and one
    field on it is spelled differently here: ``tool_calls[].function.arguments``. OpenAI's
    wire carries a JSON *string*; this API documents a JSON *object* — "arguments: JSON object
    of arguments to pass to the function" (docs.ollama.com/api/chat, read 2026-10-19). Sending
    the string is what a second turn does when it replays a call the model already made, and
    the server then has a string where it asked for an object: the call comes back empty or
    refused, so the tool round-trip breaks on the second turn and not the first.

    Parsed here, with the rule ``_validated_tool_call`` applies on the way in: an argument blob
    that does not parse is an error, never a guess.
    """
    payload = message.model_dump(mode="json", exclude_none=True)
    # A picture on this dialect (ADR-152): the native chat API keeps ``content`` a string and takes
    # the pictures as a sibling ``images`` list of **bare** base64 — no ``data:`` prefix, no type
    # (the server sniffs). So the provider-neutral field is popped and re-spelled here rather than
    # dumped: the literal key ``images`` happens to be this API's own word, but its value shape is
    # not ``MessageImage``, and sending those objects would be a payload this server refuses.
    images = payload.pop("images", None)
    if images:
        payload["images"] = [image["data"] for image in images]
    calls = payload.get("tool_calls")
    if not isinstance(calls, list):
        return payload
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            continue
        raw = function.get("arguments")
        if not isinstance(raw, str):
            continue
        if not raw.strip():
            function["arguments"] = {}
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise MalformedToolCall(
                f"replayed tool call arguments are not valid JSON: {exc}", raw=raw
            ) from exc
        if not isinstance(parsed, dict):
            raise MalformedToolCall("replayed tool call arguments are not an object", raw=raw)
        function["arguments"] = parsed
    return payload


def _think_flag(effort: str | None) -> bool | None:
    """``reasoning_effort`` onto the documented top-level ``think`` field; ``None`` = send nothing.

    Documented shape (docs.ollama.com/api/chat, read 2026-10-19): ``think`` is a **top-level**
    field — not an ``options`` key, where an unknown key would be silently ignored — taking a
    boolean or a model-defined string, with ``null`` meaning "the model's default". The picker's
    words are not model names, so they map onto the boolean, and honestly so: this engine has no
    budget knob, so ``low``, ``medium`` and ``high`` are the same request here. ``auto`` sends no
    field at all, which is the only way to ask for the model's own default.
    """
    if not effort or effort == "auto":
        return None
    return effort != "none"


def _validated_tool_call(raw: Any, index: int) -> ToolCall:
    """One complete tool call, validated before anything can run.

    Ollama delivers the whole call in one stream line rather than as fragments, so there is
    nothing to reassemble — but ``function.arguments`` still has to be an object. A call
    whose arguments are not one is an error, never a guess, the same rule
    ``wire.finalize_tool_calls`` applies to the OpenAI dialect. An ``id`` the server did not
    send is synthesised, because the runtime keys tool results by it.
    """
    call = _mapping(raw)
    function = _mapping(call.get("function"))
    name = function.get("name")
    if not isinstance(name, str) or not name:
        raise MalformedToolCall(f"tool call #{index} has no name", raw=str(raw))
    arguments = function.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise MalformedToolCall(f"tool call {name!r} arguments are not an object", raw=str(raw))
    call_id = call.get("id")
    return ToolCall(
        id=call_id if isinstance(call_id, str) and call_id else f"call_{index}",
        name=name,
        arguments=arguments,
        raw_arguments=json.dumps(arguments),
    )


def _tags(response: httpx.Response) -> list[ModelInfo]:
    """``GET /api/tags`` rows, measured empty on this machine: ``{"models": []}``."""
    models = _mapping_list(json_or_empty(response).get("models"))
    out: list[ModelInfo] = []
    for row in models:
        name = row.get("name") or row.get("model")
        if isinstance(name, str) and name:
            out.append(ModelInfo(id=name))
    return out


def _reason(result: Any) -> str:
    if isinstance(result, BaseException):
        return type(result).__name__
    if isinstance(result, httpx.Response):
        return f"http_{result.status_code}"
    return "unknown"


def _ms(started: float) -> float:
    return round((monotonic() - started) * 1000, 1)


# --------------------------------------------------------------------- field readers
#
# Every reader below returns None instead of a default. A missing field is a thing this
# build does not know, and 0 is a number the panel would print as if it had measured it —
# the same rule strata.py applies to its instrument panel, restated here rather than
# imported, because the two payloads are different shapes and should not be coupled.


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _mapping_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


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


def _gib(source: Mapping[str, Any], key: str) -> float | None:
    """Bytes as GiB. ``/api/ps`` reports ``size_vram`` in bytes; the panel's unit is GiB.

    The unit is in the field name on purpose: "5.0" on its own is the sort of number a panel
    gets wrong by one binary prefix, and GB/GiB disagree by 7% at this size.
    """
    value = _num(source, key)
    return None if value is None else round(value / _GIB, 2)
