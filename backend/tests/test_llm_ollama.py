"""Ollama's native ``/api/*`` dialect, pinned against respx mocks. No network.

The discovery and error bodies here are the ones measured on this machine against Ollama
0.34.4 on 2026-10-18: ``/api/version`` → ``{"version": "0.34.4"}``, ``/api/tags`` and
``/api/ps`` → ``{"models": []}``, and ``POST /api/chat`` with a missing model → the bare
string ``{"error": "model 'nope-not-here' not found"}``. No model is pulled here, so the
``/api/chat`` **stream** could not be measured live: its fixtures are the documented shape
— one JSON object per line, complete ``tool_calls``, the ``done`` line carrying the
engine's own ``eval_count``/``eval_duration`` — labelled as that, not as measurements.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from maximus.llm.ollama import OllamaProvider
from maximus.llm.types import (
    ContentDelta,
    GenerationParams,
    MalformedToolCall,
    Message,
    MessageImage,
    ProviderError,
    ProviderUnavailable,
    ReasoningDelta,
    StreamEnd,
    ToolCallReady,
)

BASE = "http://127.0.0.1:11434"


def ndjson(*lines: dict[str, Any]) -> str:
    return "".join(json.dumps(line) + "\n" for line in lines)


def chat_line(content: str) -> dict[str, Any]:
    return {"model": "qwen3:8b", "message": {"role": "assistant", "content": content},
            "done": False}


def done_line(**fields: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"model": "qwen3:8b", "done": True, "done_reason": "stop"}
    payload.update(fields)
    return payload


def provider(**kwargs: Any) -> OllamaProvider:
    """A provider that names a model, because these fixtures are about the wire.

    A default install names none — ``llm.model`` is empty and means "discover" — and what the
    provider does then is a claim of its own, asserted in
    ``test_an_empty_model_is_asked_for_rather_than_sent_empty`` rather than paid for in every
    fixture below.
    """
    kwargs.setdefault("model", "qwen3:8b")
    return OllamaProvider(BASE, **kwargs)


async def drain(
    provider: OllamaProvider, params: GenerationParams | None = None
) -> list[Any]:
    events: list[Any] = []
    async for event in provider.stream(
        [Message(role="user", content="hi")], params or GenerationParams()
    ):
        events.append(event)
    return events


# --------------------------------------------------------------------------- streaming


@respx.mock
async def test_plain_answer_split_over_ndjson_lines():
    respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(
            200,
            text=ndjson(
                chat_line("Hello"),
                chat_line(" world"),
                done_line(eval_count=12, prompt_eval_count=30),
            ),
        )
    )
    events = await drain(provider())

    assert "".join(e.text for e in events if isinstance(e, ContentDelta)) == "Hello world"
    assert isinstance(events[-1], StreamEnd)
    assert events[-1].finish_reason == "stop"


@respx.mock
async def test_thinking_reaches_reasoning_and_never_content():
    """ADR-004: the private chain of thought is tagged, whatever the build calls it.

    Documented shape, not measured here: ``thinking`` is the documented field and
    ``reasoning`` is the one some builds use; both must land as ``ReasoningDelta``.
    """
    respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(
            200,
            text=ndjson(
                {"message": {"role": "assistant", "thinking": "Let me check"}, "done": False},
                {"message": {"role": "assistant", "reasoning": " the arithmetic"}, "done": False},
                chat_line("4"),
                done_line(),
            ),
        )
    )
    events = await drain(provider())

    reasoning = "".join(e.text for e in events if isinstance(e, ReasoningDelta))
    content = "".join(e.text for e in events if isinstance(e, ContentDelta))
    assert reasoning == "Let me check the arithmetic"
    assert content == "4"


@respx.mock
async def test_complete_tool_call_line_becomes_a_ready_call():
    """Ollama delivers the whole call in one line, not as fragments (documented shape)."""
    respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(
            200,
            text=ndjson(
                {
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "function": {
                                    "name": "calculator",
                                    "arguments": {"expression": "127*89"},
                                }
                            }
                        ],
                    },
                    "done": False,
                },
                done_line(),
            ),
        )
    )
    events = await drain(provider())
    calls = [e for e in events if isinstance(e, ToolCallReady)]

    assert len(calls) == 1
    assert calls[0].call.name == "calculator"
    assert calls[0].call.arguments == {"expression": "127*89"}
    assert calls[0].call.id.startswith("call_"), "the server sent no id, so one was synthesised"
    assert events[-1].finish_reason == "tool_calls"


@respx.mock
async def test_two_call_lines_get_two_ids():
    """The synthesised id is counted across the stream, not per line.

    This wire delivers one complete call per line, so an index that restarts for every line hands
    the same id to two calls. The runtime keys tool results by id, so the second result lands on
    the first call — and a transcript replayed through the Anthropic dialect carries two
    ``tool_use`` blocks with one id, which this repo's own contract validator refuses.
    """

    def call_line(name: str) -> dict[str, Any]:
        return {
            "message": {
                "role": "assistant",
                "tool_calls": [{"function": {"name": name, "arguments": {}}}],
            },
            "done": False,
        }

    respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(
            200, text=ndjson(call_line("list_dir"), call_line("read_file"), done_line())
        )
    )
    events = await drain(provider())
    calls = [e for e in events if isinstance(e, ToolCallReady)]

    assert [c.call.name for c in calls] == ["list_dir", "read_file"]
    assert [c.call.id for c in calls] == ["call_0", "call_1"]


@respx.mock
async def test_non_object_arguments_raise_instead_of_being_executed():
    respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(
            200,
            text=ndjson(
                {
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {"function": {"name": "calculator", "arguments": "127*89"}}
                        ],
                    },
                    "done": False,
                },
                done_line(),
            ),
        )
    )
    with pytest.raises(MalformedToolCall):
        await drain(provider())


@respx.mock
async def test_usage_and_rates_come_from_the_engines_own_durations():
    """Round numbers so the arithmetic is asserted, not approximated.

    Documented shape, not measured here (no model is pulled): 100 completion tokens over
    1 s of ``eval_duration`` is 100 t/s, and 200 prompt tokens over 0.5 s of
    ``prompt_eval_duration`` is 400 t/s. The denominators are the engine's own
    nanoseconds — this is the difference from ``openai.py``, which divides by our clock.
    """
    respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(
            200,
            text=ndjson(
                chat_line("x"),
                done_line(
                    eval_count=100,
                    eval_duration=1_000_000_000,
                    prompt_eval_count=200,
                    prompt_eval_duration=500_000_000,
                    total_duration=2_000_000_000,
                ),
            ),
        )
    )
    provider = OllamaProvider(BASE, model="qwen3:8b")
    events = await drain(provider)
    end = events[-1]
    assert end.usage is not None
    assert (end.usage.prompt_tokens, end.usage.completion_tokens, end.usage.total_tokens) == (
        200,
        100,
        300,
    )

    respx.get(f"{BASE}/api/ps").mock(return_value=httpx.Response(200, json={"models": []}))
    snapshot = await provider.metrics()
    assert snapshot.decode_tok_s == 100.0
    assert snapshot.last_decode_tok_s == 100.0
    assert snapshot.prefill_tok_s == 400.0
    assert snapshot.context_used == 200
    assert snapshot.measured_by == "engine"


@respx.mock
async def test_done_reason_length_survives_the_mapping():
    respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(
            200, text=ndjson(chat_line("x"), done_line(done_reason="length"))
        )
    )
    events = await drain(provider())
    assert events[-1].finish_reason == "length"


@respx.mock
async def test_an_unrecognised_done_reason_is_reported_not_guessed():
    """``load`` is a real Ollama reason but not one this application models; it lands on
    ``error`` rather than being laundered into ``stop`` — the rule ``map_finish`` applies."""
    respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(200, text=ndjson(chat_line("x"), done_line(done_reason="load")))
    )
    events = await drain(provider())
    assert events[-1].finish_reason == "error"


@respx.mock
async def test_a_stream_without_a_done_line_raises_rather_than_ending_cleanly():
    """A truncated stream is not a finished answer.

    This wire has no ``[DONE]`` sentinel: the object carrying ``done: true`` is the last
    one, so a socket that closes before it cut the answer off. Reporting that as a clean
    stop would let the runtime store half an answer as if the model had finished.
    """
    respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(200, text=ndjson(chat_line("half an")))
    )
    with pytest.raises(ProviderError) as excinfo:
        await drain(provider())
    assert excinfo.value.code == "stream_truncated"


@respx.mock
async def test_missing_model_answers_the_measured_bare_string_once():
    """Measured on 2026-10-18: ``POST /api/chat`` with a missing model answers 404 with
    ``{"error": "model 'nope-not-here' not found"}`` — a bare string, not the nested
    object the same server sends on its ``/v1`` layer. A 404 is not retryable, and the
    call count is the assertion that it was not retried."""
    route = respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(404, json={"error": "model 'nope-not-here' not found"})
    )
    with pytest.raises(ProviderError) as excinfo:
        await drain(OllamaProvider(BASE, model="nope-not-here"))

    assert excinfo.value.code == "http_404"
    assert excinfo.value.retryable is False
    assert "model 'nope-not-here' not found" in excinfo.value.message
    assert route.call_count == 1


@respx.mock
async def test_connect_error_becomes_provider_unavailable_after_the_retries():
    route = respx.post(f"{BASE}/api/chat").mock(
        side_effect=httpx.ConnectError("connection refused")
    )
    with pytest.raises(ProviderUnavailable):
        await drain(provider())
    assert route.call_count == 3, "two retries, because nothing had been emitted yet"


@respx.mock
async def test_request_body_carries_the_documented_options():
    """Documented shape, not measured here: the body this dialect expects."""
    route = respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(200, text=ndjson(done_line()))
    )
    params = GenerationParams(
        temperature=0.2,
        top_p=0.9,
        max_tokens=512,
        stop=["END"],
        tools=[{"function": {"name": "ping"}}],
    )
    await drain(OllamaProvider(BASE, model="qwen3:8b"), params)

    body = json.loads(route.calls.last.request.content)
    assert body["model"] == "qwen3:8b"
    assert body["stream"] is True
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert body["options"] == {
        "temperature": 0.2,
        "top_p": 0.9,
        "num_predict": 512,
        "stop": ["END"],
    }
    assert body["tools"] == [{"function": {"name": "ping"}}]


@respx.mock
async def test_an_empty_model_is_asked_for_rather_than_sent_empty():
    """A default install names no model — ``llm.model`` is empty and means "discover"
    (``config.py``) — and this engine cannot load an id of nothing.

    Measured on 2026-10-18 by ``scripts/engine-probe.mjs``, against a scripted Ollama on
    loopback: the first body of a turn went out as ``{"model": "", …}``. So the id is asked for,
    once, in front of the turn.
    """
    tags = respx.get(f"{BASE}/api/tags").mock(
        return_value=httpx.Response(
            200, json={"models": [{"name": "llama3:latest", "model": "llama3:latest"}]}
        )
    )
    chat = respx.post(f"{BASE}/api/chat").mock(
        # A fresh Response per call: the stream is consumed, one object cannot answer twice.
        side_effect=lambda request: httpx.Response(200, text=ndjson(done_line()))
    )
    engine = OllamaProvider(BASE)

    await drain(engine)

    assert json.loads(chat.calls.last.request.content)["model"] == "llama3:latest"
    await drain(engine)
    assert tags.call_count == 1, "discovered once and remembered, not re-listed per turn"
    assert await engine.resolve_model() == "llama3:latest"


@respx.mock
async def test_a_turn_with_nothing_to_discover_never_opens_the_socket():
    respx.get(f"{BASE}/api/tags").mock(return_value=httpx.Response(200, json={"models": []}))
    chat = respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(200, text=ndjson(done_line()))
    )

    with pytest.raises(ProviderUnavailable) as excinfo:
        await drain(OllamaProvider(BASE))

    assert "nothing has been pulled" in excinfo.value.message
    assert chat.call_count == 0, "no request goes out under an id of nothing"


# ------------------------------------------------------------------------ health, models


@respx.mock
async def test_health_reads_the_measured_version_and_tags_bodies():
    respx.get(f"{BASE}/api/version").mock(
        return_value=httpx.Response(200, json={"version": "0.34.4"})
    )
    respx.get(f"{BASE}/api/tags").mock(return_value=httpx.Response(200, json={"models": []}))
    respx.get(f"{BASE}/api/ps").mock(return_value=httpx.Response(200, json={"models": []}))
    snapshot = await OllamaProvider(BASE).health()

    assert snapshot.reachable is True
    assert snapshot.version == "0.34.4"
    assert snapshot.loaded is False, "measured: /api/ps answers {\"models\": []}"
    assert snapshot.model is None


@respx.mock
async def test_unreachable_ollama_is_a_state_not_an_exception():
    for path in ("/api/version", "/api/tags", "/api/ps"):
        respx.get(f"{BASE}{path}").mock(side_effect=httpx.ConnectError("connection refused"))
    snapshot = await OllamaProvider(BASE).health()

    assert snapshot.reachable is False
    assert snapshot.detail == "ConnectError"


@respx.mock
async def test_nothing_pulled_lists_nothing_and_resolves_to_nothing():
    """Measured: ``/api/tags`` answers ``{"models": []}`` on this machine. The refusal has
    to say what is actually true here — nothing has been pulled — not "no model is served"."""
    respx.get(f"{BASE}/api/tags").mock(return_value=httpx.Response(200, json={"models": []}))
    provider = OllamaProvider(BASE)

    assert await provider.list_models() == []
    with pytest.raises(ProviderUnavailable) as excinfo:
        await provider.resolve_model()
    assert "nothing has been pulled" in excinfo.value.message


# ---------------------------------------------------------------------------- metrics


async def test_metrics_before_any_request_says_so_and_never_touches_metrics():
    """Measured on 2026-10-18: ``GET /metrics`` answers 404 ``page not found`` — Ollama
    does not expose it. The frame has to say that instead of asking for it, and the
    request count is the assertion that it does not ask.

    The context-manager form rather than the parenthesized decorator: the decorator hands
    routes to a nested router, and the point of this test is a route that is registered
    and then *not* called — which needs the routes and the transport on one router.
    """
    with respx.mock(assert_all_called=False) as router:
        ps = router.get(f"{BASE}/api/ps").mock(
            return_value=httpx.Response(200, json={"models": []})
        )
        metrics_route = router.get(f"{BASE}/metrics")
        snapshot = await OllamaProvider(BASE).metrics()

        assert snapshot.capabilities == ()
        assert snapshot.detail == "this engine exposes no /metrics, and no request has run yet"
        assert snapshot.measured_by == "engine"
        assert snapshot.provider == "ollama"
        assert snapshot.reachable is True
        assert metrics_route.call_count == 0
        assert ps.call_count == 1


@respx.mock
async def test_metrics_after_a_request_with_a_loaded_model_claims_gpu():
    """``/api/ps`` is the one place this engine says anything about VRAM. The loaded-entry
    shape (``name``, ``size_vram`` in bytes) is documented, not measured here — measured,
    this machine answers ``{"models": []}`` because nothing is pulled."""
    respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(
            200,
            text=ndjson(
                chat_line("hi"),
                done_line(
                    eval_count=100,
                    eval_duration=1_000_000_000,
                    prompt_eval_count=200,
                    prompt_eval_duration=500_000_000,
                ),
            ),
        )
    )
    respx.get(f"{BASE}/api/version").mock(
        return_value=httpx.Response(200, json={"version": "0.34.4"})
    )
    respx.get(f"{BASE}/api/tags").mock(return_value=httpx.Response(200, json={"models": []}))
    respx.get(f"{BASE}/api/ps").mock(
        return_value=httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": "qwen3:8b",
                        "model": "qwen3:8b",
                        "size": 5_000_000_000,
                        "size_vram": 5_368_709_120,  # exactly 5 GiB in bytes
                        "expires_at": "2026-10-18T12:00:00Z",
                    }
                ]
            },
        )
    )
    provider = OllamaProvider(BASE, model="qwen3:8b")
    await provider.health()
    await drain(provider)
    snapshot = await provider.metrics()

    assert snapshot.capabilities == ("rates", "context", "gpu")
    assert snapshot.vram_used_gib == 5.0
    assert snapshot.model == "qwen3:8b"
    assert snapshot.version == "0.34.4"
    assert snapshot.decode_tok_s == 100.0
    assert snapshot.prefill_tok_s == 400.0


@respx.mock
async def test_metrics_without_a_size_vram_figure_does_not_claim_gpu():
    """The panel hides cards based on ``capabilities``, so a group is named only when the
    frame fills it. Measured empty ``/api/ps`` means no ``size_vram``, so no ``"gpu"``."""
    respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(
            200,
            text=ndjson(
                chat_line("hi"),
                done_line(
                    eval_count=100,
                    eval_duration=1_000_000_000,
                    prompt_eval_count=200,
                    prompt_eval_duration=500_000_000,
                ),
            ),
        )
    )
    respx.get(f"{BASE}/api/ps").mock(return_value=httpx.Response(200, json={"models": []}))
    provider = OllamaProvider(BASE, model="qwen3:8b")
    await drain(provider)
    snapshot = await provider.metrics()

    assert snapshot.capabilities == ("rates", "context")
    assert snapshot.vram_used_gib is None
    assert snapshot.model == "qwen3:8b", "nothing resident, so the request's model answers"


@respx.mock
async def test_metrics_survive_a_failed_ps_read():
    """The rates came from the request, so a dead ``/api/ps`` cannot take the frame down."""
    respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(
            200,
            text=ndjson(
                chat_line("hi"),
                done_line(
                    eval_count=100,
                    eval_duration=1_000_000_000,
                    prompt_eval_count=200,
                    prompt_eval_duration=500_000_000,
                ),
            ),
        )
    )
    respx.get(f"{BASE}/api/ps").mock(side_effect=httpx.ConnectError("connection refused"))
    provider = OllamaProvider(BASE, model="qwen3:8b")
    await drain(provider)
    snapshot = await provider.metrics()

    assert snapshot.reachable is True
    assert snapshot.decode_tok_s == 100.0
    assert snapshot.capabilities == ("rates", "context")


# ------------------------------------------------------- first-intent pictures (ADR-152)


@respx.mock
async def test_a_picture_rides_as_bare_base64_in_the_native_images_list():
    """This dialect keeps ``content`` a string and takes pictures as a sibling list.

    ``MessageImage`` carries the media type for the dialects that need one; this API sniffs and
    is not told, so the wire must show the bare base64 — a ``data:`` URL in an ``images`` entry
    is bytes this server does not decode.
    """
    route = respx.post(f"{BASE}/api/chat").mock(
        return_value=httpx.Response(
            200, text=ndjson(chat_line("ok"), done_line(eval_count=3, prompt_eval_count=5))
        )
    )
    async for _ in provider().stream(
        [
            Message(
                role="user",
                content="look",
                images=[MessageImage(media_type="image/png", data="aGVsbG8=")],
            )
        ],
        GenerationParams(),
    ):
        pass
    body: dict[str, Any] = json.loads(route.calls.last.request.content)
    user = body["messages"][-1]
    assert user["content"] == "look"
    assert user["images"] == ["aGVsbG8="]
    assert "image_url" not in json.dumps(body)
