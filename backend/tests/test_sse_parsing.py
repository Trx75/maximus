"""SSE parsing pinned to the shapes Strata actually sends (measured 2026-01, see docs).

Fixtures reproduce: an initial empty delta, ``: keep-alive`` comment lines, reasoning
deltas interleaved with content, streamed tool-call fragments, the ``[DONE]`` sentinel,
and a socket that closes mid-event.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from maximus.llm.strata import StrataProvider
from maximus.llm.types import (
    ContentDelta,
    GenerationParams,
    MalformedToolCall,
    Message,
    MessageImage,
    ProviderError,
    ReasoningDelta,
    StreamEnd,
    ToolCallReady,
)

BASE = "http://127.0.0.1:8080"


def sse(*chunks: dict[str, Any]) -> str:
    body = ""
    for chunk in chunks:
        body += f"data: {json.dumps(chunk)}\n\n"
    return body


def chunk(delta: dict[str, Any], finish: str | None = None, **extra: Any) -> dict[str, Any]:
    payload = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "qwen3.8-flash-next-iq3_s",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    payload.update(extra)
    return payload


MODEL_ID = "qwen3.8-flash-next-iq3_s"


def served_model() -> None:
    """The engine's model list, which the stream path reads before its first turn.

    ``llm.model`` is empty by default, meaning "discover", so the stream path asks ``/v1/models``
    for an id. These fixtures used to leave that request unmocked, which is precisely how a
    ``{"model": ""}`` on every turn stayed invisible: the body was never read, so nothing noticed
    what was in it. The shape is the one the discovery test below pins.
    """
    respx.get(f"{BASE}/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {
                        "id": MODEL_ID,
                        "object": "model",
                        "status": {"value": "loaded"},
                        "meta": {"n_ctx": 262144},
                    }
                ],
            },
        )
    )


async def drain(provider: StrataProvider, messages: list[Message] | None = None):
    served_model()
    events = []
    async for event in provider.stream(
        messages or [Message(role="user", content="hi")], GenerationParams()
    ):
        events.append(event)
    return events


@respx.mock
async def test_content_and_reasoning_are_separated():
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=(
                sse(
                    chunk({"role": "assistant", "content": ""}),
                    chunk({"reasoning_content": "We need to answer"}),
                    chunk({"reasoning_content": " politely"}),
                )
                + ": keep-alive\n\n"
                + sse(
                    chunk({"content": "Hello"}),
                    chunk({"content": " world"}),
                    chunk({}, finish="stop"),
                )
                + "data: [DONE]\n\n"
            ),
        )
    )
    events = await drain(StrataProvider(BASE))

    content = "".join(e.text for e in events if isinstance(e, ContentDelta))
    reasoning = "".join(e.text for e in events if isinstance(e, ReasoningDelta))
    assert content == "Hello world"
    assert reasoning == "We need to answer politely"
    assert isinstance(events[-1], StreamEnd)
    assert events[-1].finish_reason == "stop"
    assert events[-1].request_id == "chatcmpl-test"


@respx.mock
async def test_streamed_tool_call_is_reassembled_and_validated():
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "function": {"name": "calculator", "arguments": ""},
                            }
                        ]
                    }
                ),
                chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"expression":'}}]}),
                chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"127*89"}'}}]}),
                chunk({}, finish="tool_calls"),
            ),
        )
    )
    events = await drain(StrataProvider(BASE))
    calls = [e for e in events if isinstance(e, ToolCallReady)]

    assert len(calls) == 1
    assert calls[0].call.name == "calculator"
    assert calls[0].call.arguments == {"expression": "127*89"}
    assert events[-1].finish_reason == "tool_calls"


@respx.mock
async def test_malformed_tool_call_raises_instead_of_guessing():
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "c",
                                "function": {"name": "calculator", "arguments": '{"expression":'},
                            }
                        ]
                    }
                ),
                chunk({}, finish="tool_calls"),
            ),
        )
    )
    with pytest.raises(MalformedToolCall):
        await drain(StrataProvider(BASE))


@respx.mock
async def test_tool_call_without_arguments_is_an_empty_object():
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                chunk(
                    {
                        "tool_calls": [
                            {"index": 0, "id": "c", "function": {"name": "ping", "arguments": ""}}
                        ]
                    }
                ),
                chunk({}, finish="tool_calls"),
            ),
        )
    )
    events = await drain(StrataProvider(BASE))
    assert next(e for e in events if isinstance(e, ToolCallReady)).call.arguments == {}


@respx.mock
async def test_a_cut_final_event_keeps_the_text_and_refuses_the_rest():
    """Two claims in one, and the second one is new.

    The parser keeps the fragment of a cut event rather than dropping it (ADR-017), and the text
    already streamed stays on screen. What it may not do is call the result finished: this body has
    no sentinel and no finish reason, so the stream now ends by refusing.
    """
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=sse(chunk({"content": "kept"}))
            + 'data: {"choices": [{"index": 0, "delta": {"content": "cut',
        )
    )
    served_model()
    seen: list[str] = []
    with pytest.raises(ProviderError) as excinfo:
        async for event in StrataProvider(BASE).stream(
            [Message(role="user", content="hi")], GenerationParams()
        ):
            if isinstance(event, ContentDelta):
                seen.append(event.text)
    assert "".join(seen) == "kept"
    assert excinfo.value.code == "stream_truncated"


@respx.mock
async def test_a_done_sentinel_without_a_finish_reason_is_still_a_finished_answer():
    """The sentinel is the evidence, not the finish reason. Some servers send only the first."""
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(200, text=sse(chunk({"content": "done"})) + "data: [DONE]\n\n")
    )
    events = await drain(StrataProvider(BASE))
    assert events[-1].finish_reason == "stop"


@respx.mock
async def test_a_stream_that_never_says_it_finished_is_not_a_finished_answer():
    """No sentinel and no finish reason: the socket fell over, and half an answer is not one.

    This is the shape Ollama's path has refused since it was written. The SSE paths used to call
    it a clean stop, which stored the truncated copy as the assistant's reply and told the person
    the turn was finished.
    """
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(200, text=sse(chunk({"content": "half an"})))
    )
    with pytest.raises(ProviderError) as excinfo:
        await drain(StrataProvider(BASE))
    assert excinfo.value.code == "stream_truncated"
    # Text already reached the screen, so asking again would duplicate it on the way to the fix.
    assert excinfo.value.retryable is False


@respx.mock
async def test_the_request_names_the_model_the_engine_serves():
    """``llm.model`` empty means discover it — and the discovery has to reach the body.

    Measured by this test rather than assumed: the stream path used to post ``{"model": ""}`` on
    every turn while the engine was perfectly capable of naming its loaded model, because only the
    other three dialects resolved an id on the way to a turn.
    """
    route = respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(200, text=sse(chunk({"content": "hi"})) + "data: [DONE]\n\n")
    )
    await drain(StrataProvider(BASE))

    body = json.loads(route.calls.last.request.content)
    assert body["model"] == MODEL_ID


@respx.mock
async def test_a_budget_cut_mid_tool_call_is_reported_as_a_budget_cut():
    """A call the engine never finished writing is not a malformed call.

    Reassembling cut-off JSON raises ``MalformedToolCall``, which is not retryable and blames the
    model, and it buries the one finish reason the turn runtime acts on — the budget running out,
    with the setting to raise named next to it.
    """
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "function": {
                                    "name": "shell_run",
                                    "arguments": '{"path": "C:/very/',
                                },
                            }
                        ]
                    }
                ),
                chunk({}, finish="length"),
            )
            + "data: [DONE]\n\n",
        )
    )
    events = await drain(StrataProvider(BASE))

    assert not [e for e in events if isinstance(e, ToolCallReady)]
    assert events[-1].finish_reason == "length"


@respx.mock
async def test_an_unknown_finish_reason_is_reported_not_guessed():
    """A server that says something we do not model must not be laundered into "stop"."""
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(
            200, text=sse(chunk({"content": "x"}, finish="engine_stalled")) + "data: [DONE]\n\n"
        )
    )
    events = await drain(StrataProvider(BASE))
    assert events[-1].finish_reason == "error"


@respx.mock
async def test_http_error_becomes_a_typed_provider_error():
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(503, text="model unload race")
    )
    # Typed rather than bare Exception: a guard that accepts any exception also accepts the
    # wrong one, and what is under test is that the status reached us as a code to act on.
    with pytest.raises(ProviderError) as excinfo:
        await drain(StrataProvider(BASE))
    assert excinfo.value.code == "http_503"
    assert excinfo.value.retryable is True


@respx.mock
async def test_health_aggregates_health_and_status():
    respx.get(f"{BASE}/health").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "ok",
                "max_context": 262144,
                "model": "qwen3.8-flash-next-iq3_s",
                "images": True,
                "api_key": False,
                "loaded": True,
                "service": "strata",
            },
        )
    )
    respx.get(f"{BASE}/status").mock(
        return_value=httpx.Response(
            200,
            json={
                "busy": True,
                "queued": 1,
                "phase": "writing",
                "generated": 42,
                "tokens_per_s": 97.4,
            },
        )
    )
    snapshot = await StrataProvider(BASE).health()

    assert snapshot.reachable and snapshot.loaded
    assert snapshot.model == "qwen3.8-flash-next-iq3_s"
    assert snapshot.max_context == 262144
    assert snapshot.busy is True and snapshot.queued == 1
    assert snapshot.tokens_per_s == 97.4


@respx.mock
async def test_unreachable_server_is_a_state_not_an_exception():
    respx.get(f"{BASE}/health").mock(side_effect=httpx.ConnectError("connection refused"))
    respx.get(f"{BASE}/status").mock(side_effect=httpx.ConnectError("connection refused"))
    snapshot = await StrataProvider(BASE).health()

    assert snapshot.reachable is False
    assert snapshot.detail == "ConnectError"


@respx.mock
async def test_model_discovery_never_assumes_an_id():
    respx.get(f"{BASE}/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {
                        "id": "qwen3.8-flash-next-iq3_s",
                        "object": "model",
                        "status": {"value": "loaded"},
                        "meta": {"n_ctx": 262144},
                    }
                ],
            },
        )
    )
    provider = StrataProvider(BASE)
    assert await provider.resolve_model() == "qwen3.8-flash-next-iq3_s"


@respx.mock
async def test_a_picture_on_the_strata_wire_gets_the_same_openai_shape_as_openai():
    """ADR-152 across providers: the two OpenAI-shaped providers must send one payload.

    ``strata.py`` and ``openai.py`` both spell ``messages`` through ``openai_message_payload``;
    this is the outbound-body half of the claim that they do. The engine on this machine is
    Strata, so the picture the person attached has to arrive here, in this shape — this is the
    provider the feature ships against first.
    """
    route = respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=sse(chunk({"content": "seen"}, finish="stop")),
            headers={"content-type": "text/event-stream"},
        )
    )
    await drain(
        StrataProvider(BASE),
        messages=[
            Message(
                role="user",
                content="see it?",
                images=[MessageImage(media_type="image/png", data="aGVsbG8=")],
            )
        ],
    )
    body: dict[str, Any] = json.loads(route.calls.last.request.content)
    user = body["messages"][-1]
    assert "images" not in user
    assert user["content"] == [
        {"type": "text", "text": "see it?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8="}},
    ]
