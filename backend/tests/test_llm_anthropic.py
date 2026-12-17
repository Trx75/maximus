"""Anthropic's request and stream shapes, pinned against respx mocks.

No Anthropic credential was used to write these fixtures: the bodies are copied from the
documented stream events (``message_start`` … ``content_block_delta`` … ``message_stop``),
and the conversions the internal shape forces — system extraction, ``tool_result`` blocks,
role merging, the thinking-budget mapping — are asserted on the request body respx
captured. Everything asserted here is a claim about the documented wire shape, not a
measurement of a live server.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from maximus.llm.anthropic import AnthropicProvider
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

BASE = "https://api.anthropic.com/v1"


def provider(**kwargs: Any) -> AnthropicProvider:
    """Names a model by default, because these fixtures are about the wire.

    A default install names none — ``llm.model`` is empty and means "discover" — and what the
    provider does then is asserted on its own, in
    ``test_an_empty_model_is_asked_for_rather_than_sent_empty``.
    """
    kwargs.setdefault("model", "claude-test")
    return AnthropicProvider(BASE, api_key="sk-test", **kwargs)


def sse(*events: dict[str, Any]) -> str:
    """Named SSE events, as this API sends them. ``iter_sse`` ignores the ``event:`` line;
    the payload repeats the name as ``type``, which is what the provider dispatches on."""
    body = ""
    for event in events:
        body += f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
    return body


def message_start(usage: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "type": "message_start",
        "message": {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "claude-test",
            "usage": usage
            or {"input_tokens": 10, "cache_read_input_tokens": 0, "output_tokens": 1},
        },
    }


def text_block(index: int = 0) -> dict[str, Any]:
    return {
        "type": "content_block_start",
        "index": index,
        "content_block": {"type": "text", "text": ""},
    }


def text_delta(text: str, index: int = 0) -> dict[str, Any]:
    return {
        "type": "content_block_delta",
        "index": index,
        "delta": {"type": "text_delta", "text": text},
    }


def thinking_delta(text: str, index: int = 0) -> dict[str, Any]:
    return {
        "type": "content_block_delta",
        "index": index,
        "delta": {"type": "thinking_delta", "thinking": text},
    }


def json_delta(partial: str, index: int = 0) -> dict[str, Any]:
    return {
        "type": "content_block_delta",
        "index": index,
        "delta": {"type": "input_json_delta", "partial_json": partial},
    }


def block_stop(index: int = 0) -> dict[str, Any]:
    return {"type": "content_block_stop", "index": index}


def message_delta(stop_reason: str | None, usage: dict[str, Any] | None = None) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason} if stop_reason else {},
    }
    if usage:
        event["usage"] = usage
    return event


def message_stop() -> dict[str, Any]:
    return {"type": "message_stop"}


def short_stream(stop_reason: str = "end_turn") -> str:
    return sse(
        message_start(),
        text_block(),
        text_delta("ok"),
        block_stop(),
        message_delta(stop_reason, {"output_tokens": 1}),
        message_stop(),
    )


def ok_stream(stop_reason: str = "end_turn") -> httpx.Response:
    """The canned 200 most request-shape tests only need to read the body back from."""
    return httpx.Response(200, text=short_stream(stop_reason))


async def drain(
    provider: AnthropicProvider,
    messages: list[Message] | None = None,
    params: GenerationParams | None = None,
) -> list[Any]:
    events = []
    async for event in provider.stream(
        messages or [Message(role="user", content="hi")], params or GenerationParams()
    ):
        events.append(event)
    return events


def body_of(route: respx.MockRouter | respx.Route) -> dict[str, Any]:
    """The JSON body of the last request the route saw.

    Typed for both shapes the tests hand it: the router a ``@respx.mock`` function receives, and
    the single route a ``respx.post(...)`` call returns. Both keep their own call list.
    """
    body: dict[str, Any] = json.loads(route.calls.last.request.content)
    return body


# ---------------------------------------------------------------------------- streaming


@respx.mock
async def test_answer_split_across_text_deltas():
    route = respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                message_start(),
                text_block(),
                text_delta("Hel"),
                text_delta("lo there"),
                block_stop(),
                message_delta("end_turn", {"output_tokens": 7}),
                message_stop(),
            ),
        )
    )
    events = await drain(provider())

    assert "".join(e.text for e in events if isinstance(e, ContentDelta)) == "Hello there"
    assert not [e for e in events if isinstance(e, ReasoningDelta)]
    end = events[-1]
    assert isinstance(end, StreamEnd)
    assert end.finish_reason == "stop"
    assert end.request_id == "msg_test"
    assert route.called


@respx.mock
async def test_ping_and_keep_alive_lines_are_ignored():
    respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            200,
            text=sse(message_start())
            + "event: ping\ndata: {\"type\": \"ping\"}\n\n"
            + sse(text_block(), text_delta("kept"), block_stop())
            + ": keep-alive\n\n"
            + sse(message_delta("end_turn", {"output_tokens": 1}), message_stop()),
        )
    )
    events = await drain(provider())
    assert "".join(e.text for e in events if isinstance(e, ContentDelta)) == "kept"


@respx.mock
async def test_a_stream_cut_before_it_says_stop_is_not_a_finished_answer():
    """This API closes a finished stream with ``message_stop``, after naming why it stopped.

    Neither arrived, so what arrived was a socket that fell over. Reporting that as a clean stop
    stores the truncated copy as the assistant's reply and tells the person the turn finished.
    """
    respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            200,
            text=sse(message_start(), text_block(), text_delta("half an"), block_stop()),
        )
    )
    with pytest.raises(ProviderError) as excinfo:
        await drain(provider())
    assert excinfo.value.code == "stream_truncated"


@respx.mock
async def test_a_gateway_that_closes_with_the_openai_sentinel_is_not_called_truncated(caplog):
    """Anthropic events, OpenAI ending: the sentinel is the server's own word that it finished.

    (The audit's anthropic.py:365 finding, 2026-11-12.) This reader used to let ``DONE_CHUNK``
    fall into its "not modelled" arm, so the loop ended with neither stop signal on record and
    the check below called the answer truncated — refusing, and retrying, a stream a gateway had
    explicitly ended. ``openai.py`` and ``strata.py`` already recognise the sentinel by identity;
    this dialect now answers it the same way, with the crossing logged. The pin above stays: no
    stop signal AND no sentinel is still a socket that fell over.
    """
    respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            200,
            text=sse(message_start(), text_block(), text_delta("all of it"), block_stop())
            + "data: [DONE]\n\n",
        )
    )
    with caplog.at_level("WARNING", logger="maximus.llm"):
        events = await drain(provider())
    assert "".join(e.text for e in events if isinstance(e, ContentDelta)) == "all of it"
    # And it ends the way this reader already ends a ``message_stop`` that arrived with no
    # ``stop_reason`` in the ``message_delta``: as ``stop``, the server's word, not a reason
    # this client invented. (Asserted so the sentinel path cannot quietly grow its own story.)
    assert [e.finish_reason for e in events if isinstance(e, StreamEnd)] == ["stop"]
    assert "[DONE] sentinel" in caplog.text


@respx.mock
async def test_thinking_delta_is_reasoning_and_never_content():
    """ADR-004: the private chain of thought must never reach the transcript."""
    respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                message_start(),
                {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
                thinking_delta("private chain", index=0),
                thinking_delta(" of thought", index=0),
                {"type": "content_block_delta", "index": 0,
                 "delta": {"type": "signature_delta", "signature": "sig"}},
                block_stop(0),
                text_block(1),
                text_delta("visible answer", index=1),
                block_stop(1),
                message_delta("end_turn", {"output_tokens": 9}),
                message_stop(),
            ),
        )
    )
    events = await drain(provider())

    reasoning = "".join(e.text for e in events if isinstance(e, ReasoningDelta))
    content = "".join(e.text for e in events if isinstance(e, ContentDelta))
    assert reasoning == "private chain of thought"
    assert content == "visible answer"


@respx.mock
async def test_tool_call_assembled_from_input_json_fragments():
    respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                message_start(),
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "tool_use", "id": "toolu_1", "name": "calculator"},
                },
                json_delta('{"exp'),
                json_delta('ression": "127*89"}'),
                block_stop(),
                message_delta("tool_use", {"output_tokens": 12}),
                message_stop(),
            ),
        )
    )
    events = await drain(provider())
    calls = [e for e in events if isinstance(e, ToolCallReady)]

    assert len(calls) == 1
    assert calls[0].call.id == "toolu_1"
    assert calls[0].call.name == "calculator"
    assert calls[0].call.arguments == {"expression": "127*89"}
    assert calls[0].call.raw_arguments == '{"expression": "127*89"}'
    end = events[-1]
    assert isinstance(end, StreamEnd)
    assert end.finish_reason == "tool_calls"


@respx.mock
async def test_unparseable_tool_arguments_raise_with_the_raw_text_attached():
    respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                message_start(),
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "tool_use", "id": "toolu_1", "name": "calculator"},
                },
                json_delta('{"expression":'),
                block_stop(),
                message_delta("tool_use", {"output_tokens": 4}),
                message_stop(),
            ),
        )
    )
    with pytest.raises(MalformedToolCall) as excinfo:
        await drain(provider())
    assert excinfo.value.raw == '{"expression":'


@respx.mock
async def test_a_tool_block_whose_start_never_arrived_is_reported_and_not_dropped():
    """A gateway that swallows ``content_block_start`` can still hand over the arguments.

    The deltas name the block by index, so the arguments have somewhere to go even when the event
    that opens the block is missing. Accumulating them into a slot made on the spot means the call
    reaches the one validator this build has, and it says what is wrong: a call with no name. The
    branch used to look the slot up instead, so every argument byte was discarded and the stop
    event popped nothing — a turn that ends with no tool call and no word about it, under a finish
    reason of ``tool_calls``. Measured against the pre-fix branch (lookup instead of make): the
    same stream ends cleanly with zero calls.
    """
    respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                message_start(),
                # Index 2 was never opened: no ``content_block_start`` for it anywhere.
                json_delta('{"expression":', index=2),
                json_delta(' "127*89"}', index=2),
                block_stop(2),
                message_delta("tool_use", {"output_tokens": 12}),
                message_stop(),
            ),
        )
    )
    with pytest.raises(MalformedToolCall) as excinfo:
        await drain(provider())

    assert "no name" in excinfo.value.message, (
        "the honest report is that the call arrived without a name, not that nothing happened"
    )
    assert excinfo.value.raw == '{"expression": "127*89"}', (
        "the arguments the gateway did send are kept, so the person can see what was asked for"
    )


@respx.mock
async def test_unparseable_outgoing_tool_arguments_raise_before_the_request():
    """The same rule on the way out: a half-formed call is never sent."""
    route = respx.post(f"{BASE}/messages").mock(return_value=ok_stream())
    with pytest.raises(MalformedToolCall) as excinfo:
        await drain(
            provider(),
            [
                Message(
                    role="assistant",
                    tool_calls=[
                        {
                            "id": "toolu_1",
                            "type": "function",
                            "function": {"name": "calculator", "arguments": "{oops"},
                        }
                    ],
                )
            ],
        )
    assert excinfo.value.raw == "{oops"
    assert not route.called


@respx.mock
async def test_stream_error_event_becomes_a_typed_provider_error():
    respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                message_start(),
                text_block(),
                text_delta("partial"),
                {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
            ),
        )
    )
    with pytest.raises(ProviderError) as excinfo:
        await drain(provider())
    assert excinfo.value.code == "stream_error"
    assert "Overloaded" in excinfo.value.message


@pytest.mark.parametrize(
    ("stop_reason", "expected"),
    [
        ("end_turn", "stop"),
        ("max_tokens", "length"),
        ("stop_sequence", "error"),
        ("tool_use", "tool_calls"),
        ("model_refused", "error"),  # unrecognised is reported, not guessed at
    ],
)
@respx.mock
async def test_stop_reason_mapping(stop_reason: str, expected: str):
    respx.post(f"{BASE}/messages").mock(return_value=ok_stream(stop_reason))
    events = await drain(provider())
    end = events[-1]
    assert isinstance(end, StreamEnd)
    assert end.finish_reason == expected


@respx.mock
async def test_usage_maps_onto_internal_usage():
    respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                message_start(
                    {"input_tokens": 120, "cache_read_input_tokens": 40, "output_tokens": 1}
                ),
                text_block(),
                text_delta("ok"),
                block_stop(),
                message_delta("end_turn", {"output_tokens": 30}),
                message_stop(),
            ),
        )
    )
    events = await drain(provider())
    end = events[-1]
    assert isinstance(end, StreamEnd)
    assert end.usage is not None
    # The cache reads are part of the prompt even though this API bills them separately.
    assert end.usage.prompt_tokens == 160
    assert end.usage.completion_tokens == 30
    assert end.usage.total_tokens == 190


@respx.mock
async def test_a_prompt_that_was_entirely_a_cache_read_is_not_reported_as_no_prompt():
    """The add-back used to require ``input_tokens`` to be present. A gateway that omits the
    uncached count — because it was zero, and some writers omit zero — still says how big the
    prompt was through ``cache_read_input_tokens``; dropping that number made the panel's
    context figure read zero for the one turn shape where the whole prompt came back from
    cache."""
    respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                message_start({"cache_read_input_tokens": 9_000, "output_tokens": 1}),
                text_block(),
                text_delta("ok"),
                block_stop(),
                message_delta("end_turn", {"output_tokens": 30}),
                message_stop(),
            ),
        )
    )
    events = await drain(provider())
    end = events[-1]
    assert isinstance(end, StreamEnd)
    assert end.usage is not None
    assert end.usage.prompt_tokens == 9_000
    assert end.usage.completion_tokens == 30
    assert end.usage.total_tokens == 9_030


@respx.mock
async def test_the_tokens_written_into_the_cache_count_as_prompt_tokens_too():
    """``input_tokens`` is only the uncached part, and this API bills the prompt in three pieces.

    The context card shows the whole prompt, so both cache sides are added back: what came out of
    the cache and what this request wrote into it. The write side is the piece a first turn against
    a cached prompt pays for, and leaving it out under-reported the context of exactly the turn that
    built the cache. Documented fields of this API's usage object; the arithmetic is on that shape,
    not a measurement of a live server — there is no Anthropic credential on this machine.
    """
    respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                message_start(
                    {
                        "input_tokens": 120,
                        "cache_creation_input_tokens": 8_000,
                        "cache_read_input_tokens": 4_000,
                        "output_tokens": 1,
                    }
                ),
                text_block(),
                text_delta("ok"),
                block_stop(),
                message_delta("end_turn", {"output_tokens": 30}),
                message_stop(),
            ),
        )
    )
    events = await drain(provider())
    end = events[-1]
    assert isinstance(end, StreamEnd)
    assert end.usage is not None
    assert end.usage.prompt_tokens == 12_120, "uncached + written into cache + read from cache"
    assert end.usage.completion_tokens == 30
    assert end.usage.total_tokens == 12_150


# ------------------------------------------------------------------- request conversion


@respx.mock
async def test_system_messages_move_to_the_top_level():
    route = respx.post(f"{BASE}/messages").mock(return_value=ok_stream())
    await drain(
        provider(),
        [
            Message(role="system", content="You are terse."),
            Message(role="system", content="Answer in French."),
            Message(role="user", content="hi"),
        ],
    )
    body = body_of(route)
    assert body["system"] == "You are terse.\n\nAnswer in French."
    assert [m["role"] for m in body["messages"]] == ["user"]
    # max_tokens is required by this API, so it is always sent.
    assert body["max_tokens"] == 2048


@respx.mock
async def test_tool_result_becomes_a_block_and_consecutive_roles_merge():
    """A tool result lands on the user side, and Anthropic alternates roles — so the tool
    result and the user's next message must arrive as one turn, not two."""
    route = respx.post(f"{BASE}/messages").mock(return_value=ok_stream())
    await drain(
        provider(),
        [
            Message(role="user", content="What is 127*89?"),
            Message(
                role="assistant",
                tool_calls=[
                    {
                        "id": "toolu_1",
                        "type": "function",
                        "function": {"name": "calculator", "arguments": '{"expression": "127*89"}'},
                    }
                ],
            ),
            Message(role="tool", content="11303", tool_call_id="toolu_1"),
            Message(role="user", content="thanks"),
        ],
    )
    body = body_of(route)
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "What is 127*89?"}]},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "calculator",
                    "input": {"expression": "127*89"},
                }
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "11303"},
                {"type": "text", "text": "thanks"},
            ],
        },
    ]


@respx.mock
async def test_tool_definitions_are_converted_at_the_boundary():
    route = respx.post(f"{BASE}/messages").mock(return_value=ok_stream())
    params = GenerationParams(
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "calculator",
                    "description": "Evaluate an expression",
                    "parameters": {
                        "type": "object",
                        "properties": {"expression": {"type": "string"}},
                    },
                },
            }
        ]
    )
    await drain(provider(), params=params)
    assert body_of(route)["tools"] == [
        {
            "name": "calculator",
            "description": "Evaluate an expression",
            "input_schema": {"type": "object", "properties": {"expression": {"type": "string"}}},
        }
    ]


@pytest.mark.parametrize(
    ("effort", "max_tokens", "expect_budget"),
    [
        ("low", 8192, 1024),
        ("medium", 8192, 4096),
        ("high", 32768, 16384),
        # The shipped default budget with the picker on `high`. The old rule clamped to
        # `max_tokens - 1` = 8191, which the API accepts and then answers with nothing, because
        # thinking tokens count toward max_tokens. This is the case that was wrong in the field.
        ("high", 8192, 7168),
        ("high", 2048, 1024),  # clamped to leave the answer its room, not merely below the cap
        ("auto", 8192, None),
        ("none", 8192, None),
        ("low", 1024, None),  # no budget satisfies both bounds; send no thinking at all
        ("low", 2047, None),  # 1023 would clear the API's floor and leave 1024 for the answer
    ],
)
@respx.mock
async def test_reasoning_effort_maps_onto_a_thinking_budget(
    effort: str, max_tokens: int, expect_budget: int | None
):
    """Documented shape, not measured here: no Anthropic credential was used by this build."""
    route = respx.post(f"{BASE}/messages").mock(return_value=ok_stream())
    await drain(provider(), params=GenerationParams(reasoning_effort=effort, max_tokens=max_tokens))
    body = body_of(route)
    if expect_budget is None:
        assert "thinking" not in body
        assert body["temperature"] == 0.6
    else:
        assert body["thinking"] == {"type": "enabled", "budget_tokens": expect_budget}
        # This API rejects any other temperature while thinking is on (documented).
        assert body["temperature"] == 1
        assert expect_budget < body["max_tokens"]


CALCULATOR = {
    "type": "function",
    "function": {
        "name": "calculator",
        "description": "Evaluate an expression",
        "parameters": {"type": "object", "properties": {"expression": {"type": "string"}}},
    },
}


@respx.mock
async def test_a_tool_round_asks_for_no_thinking_block(caplog):
    """The tool round is where the documented replay rule lives, and this build cannot honour it.

    (A11, 2026-11-12 audit.) Anthropic's protocol requires the request that follows a tool call
    to hand back the thinking blocks its own previous assistant turn produced, unmodified and
    signed. This tree's conversation history carries text and tool calls
    (``agent/runtime.py``); a thinking block reaches that history only as a ``ReasoningDelta``
    that paints a panel and is then dropped, so a request asking for thinking *and* sending
    tools was built to be refused on exactly the round this suite has never run against the real
    API — the mocks answer the first round. Asking is therefore off while tools ride, and the
    picker's effort says so in the log rather than breaking mid-turn. The other fix — carrying
    the signed blocks through ADR-004's conversation model — is recorded as owed, not done.
    """
    route = respx.post(f"{BASE}/messages").mock(return_value=ok_stream())
    params = GenerationParams(reasoning_effort="high", max_tokens=8192, tools=[CALCULATOR])
    with caplog.at_level("INFO", logger="maximus.llm"):
        await drain(provider(), params=params)
    body = body_of(route)
    assert "thinking" not in body
    assert body["tools"], "the tools themselves still ride — only the thinking ask is off"
    # With no thinking block asked for, the picker's temperature is sendable again, as it is on
    # every call that does not ask for thinking.
    assert body["temperature"] == 0.6
    # The effort pick did not silently vanish: the reason it is not on the wire is in the log.
    assert "reasoning_effort" in caplog.text
    assert "thinking" in caplog.text


@respx.mock
async def test_the_key_and_version_headers_are_actually_sent():
    route = respx.post(f"{BASE}/messages").mock(return_value=ok_stream())
    await drain(provider())
    headers = route.calls.last.request.headers
    assert headers["x-api-key"] == "sk-test"
    assert headers["anthropic-version"] == "2023-06-01"
    assert headers["content-type"] == "application/json"


# ------------------------------------------------------------------------ failure paths


@respx.mock
async def test_401_reports_the_servers_words_and_does_not_retry():
    route = respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            401,
            json={
                "type": "error",
                "error": {"type": "authentication_error", "message": "invalid api key"},
            },
        )
    )
    with pytest.raises(ProviderError) as excinfo:
        await drain(provider())
    assert excinfo.value.code == "http_401"
    assert "invalid api key" in excinfo.value.message
    assert excinfo.value.retryable is False
    assert route.call_count == 1


@respx.mock
async def test_connect_error_is_provider_unavailable():
    route = respx.post(f"{BASE}/messages").mock(
        side_effect=httpx.ConnectError("connection refused")
    )
    with pytest.raises(ProviderUnavailable) as excinfo:
        await drain(provider(max_retries=0))
    assert excinfo.value.retryable is True
    assert route.call_count == 1


# ------------------------------------------------------------- health, models, metrics


@respx.mock
async def test_health_reachable():
    respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "type": "model",
                        "id": "claude-test-1",
                        "display_name": "Claude Test 1",
                        "created": "2026-01-01T00:00:00Z",
                    }
                ],
                "has_more": False,
            },
        )
    )
    # ``model=""`` on purpose: the point here is that the name comes from the engine's own list.
    snapshot = await provider(model="").health()
    assert snapshot.reachable is True
    assert snapshot.model == "claude-test-1"
    assert snapshot.detail == "1 model(s) listed"


@respx.mock
async def test_health_unreachable_is_a_state_not_an_exception():
    respx.get(f"{BASE}/models").mock(side_effect=httpx.ConnectError("connection refused"))
    snapshot = await provider().health()
    assert snapshot.reachable is False
    assert snapshot.detail == "ConnectError"


@respx.mock
async def test_list_models_and_resolve_model():
    route = respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "type": "model",
                        "id": "claude-a",
                        "display_name": "A",
                        "created": "2026-01-01T00:00:00Z",
                    },
                    {
                        "type": "model",
                        "id": "claude-b",
                        "display_name": "B",
                        "created": "2026-02-01T00:00:00Z",
                    },
                ]
            },
        )
    )
    models = await provider().list_models()
    assert [m.id for m in models] == ["claude-a", "claude-b"]
    # ``model=""`` on purpose: resolving is the case the helper's default exists to skip.
    assert await provider(model="").resolve_model() == "claude-a"

    # A configured model wins without asking the server.
    pinned = AnthropicProvider(BASE, api_key="sk-test", model="claude-pinned")
    assert await pinned.resolve_model() == "claude-pinned"
    assert route.call_count == 2


@respx.mock
async def test_resolve_model_without_any_model_is_unavailable():
    respx.get(f"{BASE}/models").mock(return_value=httpx.Response(200, json={"data": []}))
    with pytest.raises(ProviderUnavailable):
        await provider(model="").resolve_model()


@respx.mock
async def test_an_empty_model_is_asked_for_rather_than_sent_empty():
    """``model`` is a required field of this API, and a default install names none — ``llm.model``
    is empty and means "discover" (``config.py``).

    Measured on 2026-10-18 by ``scripts/engine-probe.mjs``: the first body of a turn went out as
    ``{"model": "", …}``. The id is therefore asked for, once, in front of the turn — and this is
    the one engine where that costs an authenticated call, which is the reason it is remembered.
    """
    listed = respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "claude-served", "type": "model"}]})
    )
    # A fresh Response per call: the stream is consumed, and one object cannot answer twice.
    messages = respx.post(f"{BASE}/messages").mock(
        side_effect=lambda request: httpx.Response(200, text=short_stream())
    )
    engine = AnthropicProvider(BASE, api_key="sk-test")

    await drain(engine)

    assert body_of(messages)["model"] == "claude-served"
    await drain(engine)
    assert listed.call_count == 1, "discovered once and remembered, not re-listed per turn"


@respx.mock
async def test_a_turn_with_nothing_to_discover_never_opens_the_socket():
    respx.get(f"{BASE}/models").mock(return_value=httpx.Response(200, json={"data": []}))
    messages = respx.post(f"{BASE}/messages").mock(return_value=ok_stream())

    with pytest.raises(ProviderUnavailable):
        await drain(AnthropicProvider(BASE, api_key="sk-test"))

    assert messages.call_count == 0, "no request goes out under an id of nothing"


async def test_metrics_before_any_request_says_so():
    snapshot = await provider().metrics()
    assert snapshot.reachable is True
    assert snapshot.capabilities == ()
    assert snapshot.measured_by == "maximus"
    assert snapshot.provider == "anthropic"
    assert "no request has run yet" in (snapshot.detail or "")
    assert snapshot.decode_tok_s is None


@respx.mock
async def test_metrics_after_a_streamed_request_are_maximus_own_figures():
    respx.post(f"{BASE}/messages").mock(
        return_value=httpx.Response(
            200,
            text=sse(
                message_start(
                    {"input_tokens": 120, "cache_read_input_tokens": 40, "output_tokens": 1}
                ),
                text_block(),
                text_delta("ok"),
                block_stop(),
                message_delta("end_turn", {"output_tokens": 30}),
                message_stop(),
            ),
        )
    )
    # One instance: the figures are the ones *this* process measured on its own last request.
    p = provider()
    await drain(p)
    snapshot = await p.metrics()

    assert snapshot.reachable is True
    assert snapshot.measured_by == "maximus"
    assert snapshot.provider == "anthropic"
    assert snapshot.capabilities == ("rates", "context")
    # The numerator is Anthropic's own token count, the denominator this process's clock.
    assert snapshot.decode_tok_s is not None
    assert snapshot.context_used == 160


# ------------------------------------------------------- first-intent pictures (ADR-152)


@respx.mock
async def test_a_picture_is_an_image_block_read_before_the_text_of_its_turn():
    route = respx.post(f"{BASE}/messages").mock(return_value=ok_stream())
    await drain(
        provider(),
        messages=[
            Message(
                role="user",
                content="what colour?",
                images=[MessageImage(media_type="image/webp", data="AAAA")],
            )
        ],
    )
    turn = body_of(route)["messages"][-1]
    assert turn["role"] == "user"
    assert turn["content"][0] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/webp", "data": "AAAA"},
    }
    assert turn["content"][1] == {"type": "text", "text": "what colour?"}
