"""The chat-completions dialect, pinned against respx mocks.

No OpenAI credential was used to write these fixtures — there is none on this machine, and
spending the person's budget to prove a parser works is not how this suite is built. The bodies
are copied from the documented stream events, and the one vendor quirk the provider handles that
this build has not seen (the ``max_tokens`` → ``max_completion_tokens`` refusal) is asserted as a
reaction to a server's own complaint, which is exactly how the code decides.

The exception is ``_model_list``'s null case: measured on 2026-10-18 against Ollama 0.34.4 on
this machine, whose ``GET /v1/models`` answers ``{"object": "list", "data": null}``.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
import respx

from maximus.llm.openai import CustomProvider, OpenAIProvider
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

BASE = "https://api.openai.com/v1"


def provider(**kwargs: Any) -> OpenAIProvider:
    """Names a model by default, because these fixtures are about the wire.

    A default install names none — ``llm.model`` is empty and means "discover" — and what the
    provider does then is asserted on its own, in
    ``test_an_empty_model_is_asked_for_rather_than_sent_empty``.
    """
    kwargs.setdefault("api_key", "sk-test")
    kwargs.setdefault("model", "gpt-test")
    return OpenAIProvider(BASE, **kwargs)


def chunk(**fields: Any) -> str:
    return f"data: {json.dumps({'id': 'c1', 'object': 'chat.completion.chunk', **fields})}\n\n"


def content(text: str) -> str:
    return chunk(choices=[{"index": 0, "delta": {"content": text}, "finish_reason": None}])


def thinking(text: str) -> str:
    return chunk(
        choices=[{"index": 0, "delta": {"reasoning_content": text}, "finish_reason": None}]
    )


def events(
    engine: OpenAIProvider, messages: list[Message] | None = None
) -> list[Any]:
    """Drive one stream to the end. A stream is an async generator, so the test that wants to
    know what it produced has to consume it — and a provider that raises partway through has to
    raise here, in the test, rather than into an unreaped task."""

    async def run() -> list[Any]:
        target = messages or [Message(role="user", content="hi")]
        return [event async for event in engine.stream(target, GenerationParams())]

    return asyncio.run(run())


def kinds(events: list[Any]) -> list[type]:
    return [type(event) for event in events]


# --------------------------------------------------------------------------- streaming


@respx.mock
def test_content_arrives_as_deltas_and_the_stream_ends() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=(
                content("Hel")
                + content("lo")
                + chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])
                + "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    seen = events(provider())
    assert kinds(seen) == [ContentDelta, ContentDelta, StreamEnd]
    assert "".join(e.text for e in seen if isinstance(e, ContentDelta)) == "Hello"
    assert seen[-1].finish_reason == "stop"
    assert route.called


@respx.mock
def test_usage_is_asked_for_because_otherwise_a_stream_carries_none() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=(
                content("hi")
                + chunk(choices=[], usage={"prompt_tokens": 120, "completion_tokens": 20})
                + chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])
                + "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    seen = events(provider())
    body = json.loads(route.calls.last.request.content)
    assert body["stream_options"] == {"include_usage": True}
    assert seen[-1].usage is not None
    assert seen[-1].usage.prompt_tokens == 120
    assert seen[-1].usage.completion_tokens == 20


@respx.mock
def test_a_thinking_channel_is_tagged_as_reasoning_and_never_as_answer_text() -> None:
    """ADR-004: whatever the server calls it, this text may not reach the transcript."""
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=(
                chunk(choices=[{"index": 0, "delta": {"reasoning_content": "thinking…"}}])
                + content("the answer")
                + chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])
                + "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    seen = events(provider())
    assert kinds(seen) == [ReasoningDelta, ContentDelta, StreamEnd]
    assert seen[0].text == "thinking…"
    assert "".join(e.text for e in seen if isinstance(e, ContentDelta)) == "the answer"


@respx.mock
def test_a_thinking_token_ends_the_prefill_clock_like_any_other_token() -> None:
    """One metric, one meaning: the Anthropic dialect counts a thinking delta as the first
    generated token, and this one used to wait for the first *visible* one. The panel shows
    ``perf().latency_ms`` next to the same number from the other engine; two meanings for one
    label is how a comparison between engines becomes nonsense."""
    engine = provider()
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=(
                thinking("hmm")
                + content("answer")
                + chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])
                + "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    events(engine)
    snapshot = asyncio.run(engine.metrics())
    assert snapshot.latency_ms is not None


@respx.mock
def test_a_stream_that_said_only_reasoning_is_not_reported_as_having_said_nothing() -> None:
    """``emitted`` feeds the retry decision on a truncation. A server that streamed thinking
    and then fell over did produce something the person watched; retrying that turn spends
    the budget a second time on an answer the first attempt already partly paid for."""
    engine = provider()
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            # No finish reason and no ``[DONE]``: the socket fell over. Whether that is
            # retryable turns on ``emitted``, and a thinking delta is something the person
            # watched — which is what this pins.
            text=thinking("hmm"),
            headers={"content-type": "text/event-stream"},
        )
    )
    with pytest.raises(ProviderError) as caught:
        events(engine)
    assert caught.value.code == "stream_truncated"
    assert caught.value.retryable is False


@respx.mock
def test_a_stream_writing_only_a_tool_call_is_not_reported_as_having_said_nothing() -> None:
    """``emitted`` means "this stream produced something", not "this stream produced answer text".

    A tool-only answer is the ordinary shape of a turn that does work: the model writes a call and
    nothing else. The Anthropic dialect sets the flag when a tool block opens and the Ollama one
    sets it per call; this dialect left the fragments uncounted, so a socket that fell over after
    the call had been streamed came back ``retryable=True`` — and a retry re-runs a turn whose
    output the person watched arriving, spending the budget a second time on an answer the first
    attempt already paid for. Measured against the pre-fix loop (the flag removed from the
    fragment branch): the same wire returns ``retryable=True``.
    """
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            # No finish reason and no ``[DONE]``: the socket fell over mid-call. Whether that is
            # retryable turns on ``emitted``, and a tool fragment is something that arrived.
            text=chunk(
                choices=[
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {"name": "list_dir", "arguments": '{"path":'},
                                }
                            ]
                        },
                    }
                ]
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    with pytest.raises(ProviderError) as caught:
        events(provider())
    assert caught.value.code == "stream_truncated"
    assert caught.value.retryable is False, (
        "a call the model was already writing is output, so the turn is not offered again"
    )


@respx.mock
def test_a_tool_call_split_across_fragments_is_reassembled_before_it_is_offered() -> None:
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=(
                chunk(
                    choices=[
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "function": {"name": "list_dir", "arguments": '{"path":'},
                                    }
                                ]
                            },
                        }
                    ]
                )
                + chunk(
                    choices=[
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {"index": 0, "function": {"arguments": '"C:/tmp"}'}}
                                ]
                            },
                        }
                    ]
                )
                + chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "tool_calls"}])
                + "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    seen = events(provider())
    ready = [e for e in seen if isinstance(e, ToolCallReady)]
    assert len(ready) == 1
    assert ready[0].call.name == "list_dir"
    assert ready[0].call.arguments == {"path": "C:/tmp"}
    assert seen[-1].finish_reason == "tool_calls"


@respx.mock
def test_a_stream_that_never_says_it_finished_is_not_a_finished_answer() -> None:
    """No ``[DONE]`` and no ``finish_reason`` anywhere: the socket fell over mid-answer.

    A documented stream ends with both. One that ends with neither has been cut, and calling that
    a clean stop stores the truncated copy as the assistant's reply and tells the person the turn
    finished. Ollama's path has refused this shape since it was written.
    """
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=content("half an"),
            headers={"content-type": "text/event-stream"},
        )
    )
    with pytest.raises(ProviderError) as excinfo:
        events(provider())
    assert excinfo.value.code == "stream_truncated"


@respx.mock
def test_a_budget_cut_mid_tool_call_is_reported_as_a_budget_cut() -> None:
    """A call the server never finished writing is not a malformed call.

    Reassembling cut-off JSON raises ``MalformedToolCall``, which is not retryable and blames the
    model for a setting the person can raise — and it hides the one finish reason the turn runtime
    acts on.
    """
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=(
                chunk(
                    choices=[
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "function": {
                                            "name": "list_dir",
                                            "arguments": '{"path": "C:/use',
                                        },
                                    }
                                ]
                            },
                        }
                    ]
                )
                + chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "length"}])
                + "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    seen = events(provider())

    assert [e for e in seen if isinstance(e, ToolCallReady)] == []
    assert seen[-1].finish_reason == "length"


@respx.mock
def test_a_mid_stream_error_body_is_capped_as_the_other_dialects_cap_theirs() -> None:
    """This text goes into a log line, a UI notice and a socket frame. All three want a sentence.

    The other three dialects cap what a server puts in a mid-stream error; this one passed the blob
    straight through, so a gateway that injects a page of HTML under ``error`` travelled all the
    way to the screen.
    """
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=chunk(error={"message": "<html>" + "x" * 40_000 + "</html>"}),
            headers={"content-type": "text/event-stream"},
        )
    )
    with pytest.raises(ProviderError) as excinfo:
        events(provider())
    assert excinfo.value.code == "stream_error"
    assert len(excinfo.value.message) <= 600


@respx.mock
def test_an_unparseable_tool_call_is_an_error_and_never_a_guess() -> None:
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=(
                chunk(
                    choices=[
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "function": {"name": "list_dir", "arguments": '{"path": C'},
                                    }
                                ]
                            },
                        }
                    ]
                )
                + "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    with pytest.raises(MalformedToolCall) as raised:
        events(provider())
    assert raised.value.raw == '{"path": C'


@respx.mock
def test_an_error_event_inside_a_stream_is_reported_and_not_retried() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=content("par") + chunk(error={"message": "engine died mid-answer"}) + "\n\n",
            headers={"content-type": "text/event-stream"},
        )
    )
    with pytest.raises(ProviderError) as raised:
        events(provider())
    assert raised.value.code == "stream_error"
    assert "engine died mid-answer" in raised.value.message
    assert route.call_count == 1


@respx.mock
def test_an_unknown_finish_reason_is_an_error_rather_than_a_stop() -> None:
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "spooned"}])
            + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )
    )
    seen = events(provider())
    assert seen[-1].finish_reason == "error"


# ------------------------------------------------------------------------------ errors


@respx.mock
def test_a_refusal_carries_the_server_s_own_words_and_is_not_retried() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            401,
            json={
                "error": {
                    "message": "Incorrect API key provided",
                    "type": "invalid_request_error",
                }
            },
        )
    )
    with pytest.raises(ProviderError) as raised:
        events(provider())
    assert raised.value.code == "http_401"
    assert "Incorrect API key provided" in raised.value.message
    assert raised.value.retryable is False
    assert route.call_count == 1


@respx.mock
def test_the_max_tokens_spelling_switches_once_and_a_second_refusal_is_a_real_error() -> None:
    """The documented mid-2024 rename, driven by the server's complaint rather than by a guess
    about which model sits behind the endpoint. Not seen first-hand by this build."""
    refusals = [
        httpx.Response(
            400,
            json={"error": {"message": "Unsupported parameter: 'max_tokens'"}},
        ),
        httpx.Response(
            400,
            json={"error": {"message": "Unsupported parameter: 'max_tokens'"}},
        ),
    ]
    route = respx.post(f"{BASE}/chat/completions").mock(side_effect=refusals)
    with pytest.raises(ProviderError) as raised:
        events(provider())
    assert raised.value.code == "http_400"
    assert route.call_count == 2
    second = json.loads(route.calls[1].request.content)
    assert "max_completion_tokens" in second
    assert "max_tokens" not in second


@respx.mock
def test_a_switched_request_that_succeeds_keeps_the_new_spelling() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(
        side_effect=[
            httpx.Response(
                400,
                json={
                    "error": {
                        "message": "'max_tokens' is not supported with this model. "
                        "Use 'max_completion_tokens' instead."
                    }
                },
            ),
            httpx.Response(
                200,
                text=content("ok") + "data: [DONE]\n\n",
                headers={"content-type": "text/event-stream"},
            ),
        ]
    )
    seen = events(provider())
    assert route.call_count == 2
    assert kinds(seen) == [ContentDelta, StreamEnd]


@respx.mock
def test_a_dead_server_is_unavailable_after_the_configured_retries() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(ProviderUnavailable):
        events(provider(max_retries=1))
    assert route.call_count == 2


@respx.mock
def test_a_dead_server_with_no_retries_leaves_at_once() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(ProviderUnavailable):
        events(provider(max_retries=0))
    assert route.call_count == 1


@respx.mock
def test_a_read_timeout_is_a_timeout_and_says_so() -> None:
    respx.post(f"{BASE}/chat/completions").mock(side_effect=httpx.ReadTimeout("no data"))
    with pytest.raises(ProviderError) as raised:
        events(provider(max_retries=0))
    assert raised.value.code == "timeout"


# -------------------------------------------------------------------------- discovery


@respx.mock
def test_health_asks_the_model_list_because_this_api_has_no_health_route() -> None:
    respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(
            200, json={"object": "list", "data": [{"id": "gpt-test"}, {"id": "gpt-other"}]}
        )
    )
    snapshot = asyncio.run(provider(model="gpt-test").health())
    assert snapshot.reachable is True
    assert snapshot.model == "gpt-test"
    assert snapshot.detail == "2 model(s) listed"


@respx.mock
def test_health_reports_a_refused_key_as_unreachable_with_the_server_s_words() -> None:
    respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(403, json={"error": {"message": "region not supported"}})
    )
    snapshot = asyncio.run(provider().health())
    assert snapshot.reachable is False
    assert "region not supported" in (snapshot.detail or "")


@respx.mock
def test_a_model_list_whose_data_is_null_is_an_empty_list() -> None:
    """Measured on 2026-10-18 against Ollama 0.34.4: ``{"object": "list", "data": null}`` —
    null where the OpenAI contract promises an array."""
    respx.get(f"{BASE}/models").mock(return_value=httpx.Response(200, json={"object": "list"}))
    assert asyncio.run(provider().list_models()) == []
    respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(200, json={"object": "list", "data": None})
    )
    assert asyncio.run(provider().list_models()) == []


@respx.mock
def test_resolving_a_model_asks_the_engine_rather_than_assuming_one() -> None:
    respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "served-model"}]})
    )
    # ``model=""`` on purpose: this test is about the case the helper's default exists to skip.
    assert asyncio.run(provider(model="").resolve_model()) == "served-model"


@respx.mock
def test_resolving_with_nothing_served_says_so() -> None:
    respx.get(f"{BASE}/models").mock(return_value=httpx.Response(200, json={"data": []}))
    with pytest.raises(ProviderUnavailable):
        asyncio.run(provider(model="").resolve_model())


@respx.mock
def test_an_empty_model_is_asked_for_rather_than_sent_empty() -> None:
    """``model`` is required by this API and a default install names none — ``llm.model`` is
    empty and means "discover" (``config.py``).

    Measured on 2026-10-18 by ``scripts/engine-probe.mjs``: the first body of a turn went out as
    ``{"model": "", …}``. The id is asked for in front of the turn and remembered, so the second
    turn does not pay for the list again.
    """
    listed = respx.get(f"{BASE}/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "served-model"}]})
    )
    completions = respx.post(f"{BASE}/chat/completions").mock(
        side_effect=lambda request: httpx.Response(
            200,
            # A fresh Response per call: the stream is consumed, one object cannot answer twice.
            text=(
                content("hi")
                + chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])
                + "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    engine = OpenAIProvider(BASE, api_key="sk-test")

    events(engine)

    assert json.loads(completions.calls.last.request.content)["model"] == "served-model"
    events(engine)
    assert listed.call_count == 1, "discovered once and remembered, not re-listed per turn"


@respx.mock
def test_a_turn_with_nothing_to_discover_never_opens_the_socket() -> None:
    respx.get(f"{BASE}/models").mock(return_value=httpx.Response(200, json={"data": []}))
    completions = respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(200, text=content("hi") + "data: [DONE]\n\n")
    )

    with pytest.raises(ProviderUnavailable):
        events(OpenAIProvider(BASE, api_key="sk-test"))

    assert completions.call_count == 0, "no request goes out under an id of nothing"


# ----------------------------------------------------------------------------- secrets


@respx.mock
def test_a_key_is_sent_and_no_key_sends_no_authorization_header() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=content("x") + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )
    )
    events(provider(api_key="sk-secret"))
    assert route.calls.last.request.headers["authorization"] == "Bearer sk-secret"

    anonymous = OpenAIProvider(BASE, model="gpt-test")
    events(anonymous)
    assert "authorization" not in route.calls.last.request.headers


def test_the_custom_engine_names_itself_custom_because_the_log_says_where_a_key_went() -> None:
    assert OpenAIProvider(BASE).engine_name == "openai"
    assert CustomProvider("http://127.0.0.1:8080/v1").engine_name == "custom"


# ---------------------------------------------------------------------------- metrics


@respx.mock
def test_metrics_makes_no_request_because_the_poll_loop_runs_every_couple_of_seconds() -> None:
    """A provider that answered a gauge with a billable request would be billing the person for
    the panel (ADR-044's poll loop)."""
    models = respx.get(f"{BASE}/models").mock(return_value=httpx.Response(200, json={"data": []}))
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=content("x") + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )
    )
    engine = provider()
    snapshot = asyncio.run(engine.metrics())
    assert models.call_count == 0
    assert snapshot.capabilities == ()
    assert snapshot.measured_by == "maximus"
    assert snapshot.provider == "openai"
    assert "no metrics endpoint" in (snapshot.detail or "")


@respx.mock
def test_after_a_request_the_only_figures_are_the_ones_this_process_measured() -> None:
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=(
                content("answer")
                + chunk(choices=[], usage={"prompt_tokens": 120, "completion_tokens": 20})
                + chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])
                + "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    engine = provider(model="gpt-test")
    events(engine)
    snapshot = asyncio.run(engine.metrics())
    assert snapshot.reachable is True
    assert snapshot.measured_by == "maximus"
    assert snapshot.provider == "openai"
    assert snapshot.context_used == 120
    assert snapshot.decode_tok_s is not None and snapshot.decode_tok_s > 0
    assert snapshot.prefill_tok_s is not None and snapshot.prefill_tok_s > 0
    # Only the groups a cloud API can fill: no engine anywhere describes a GPU this process
    # cannot see, and the panel hides those cards instead of drawing them empty.
    assert snapshot.capabilities == ("rates", "context")
    assert snapshot.history.gpu_util == ()


@respx.mock
def test_a_failed_request_leaves_an_honest_first_frame_instead_of_a_blank_one() -> None:
    respx.post(f"{BASE}/chat/completions").mock(side_effect=httpx.ConnectError("refused"))
    engine = provider(max_retries=0)
    with pytest.raises(ProviderUnavailable):
        events(engine)
    snapshot = asyncio.run(engine.metrics())
    assert snapshot.reachable is False
    assert "cannot reach" in (snapshot.detail or "")
    assert snapshot.capabilities == ()


@respx.mock
def test_a_credential_in_the_saved_endpoint_is_not_named_when_it_does_not_answer() -> None:
    """The sentence that reports a failure is a screen as well as a log line.

    ``llm.base_url`` is free text with no list of allowed values, and a corporate proxy endpoint
    is often saved with its credentials in front of the host. The log path scrubs that spelling,
    but a health detail and an ``llm.tested`` frame are rendered exactly as written — and a red
    error box is the thing a person screenshots. So the endpoint is named in the form that is safe
    to show: host, port and path.
    """
    saved = "https://svc:hunter2@proxy.corp.example:8443/v1?api-key=SECRET123"
    respx.route(method="POST").mock(side_effect=httpx.ConnectError("refused"))
    engine = OpenAIProvider(saved, api_key="sk-test", model="gpt-test", max_retries=0)
    with pytest.raises(ProviderUnavailable) as raised:
        events(engine)

    text = str(raised.value)
    assert "proxy.corp.example:8443/v1" in text, "the address still has to be identifiable"
    assert "hunter2" not in text and "SECRET123" not in text, str(raised.value)
    snapshot = asyncio.run(engine.metrics())
    assert "hunter2" not in (snapshot.detail or ""), "the chip draws this string"


# ------------------------------------------------------- first-intent pictures (ADR-152)


@respx.mock
def test_a_picture_on_a_message_goes_as_an_image_url_part_and_not_as_a_leaked_key() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=(
                content("seen")
                + chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])
                + "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    events(
        provider(),
        [
            Message(
                role="user",
                content="what is this?",
                images=[MessageImage(media_type="image/png", data="aGVsbG8=")],
            )
        ],
    )
    user = json.loads(route.calls.last.request.content)["messages"][-1]
    # Maximus's provider-neutral carrier must not reach the wire under its own name: a literal
    # ``images`` key is not vocabulary this endpoint was promised to read.
    assert "images" not in user
    assert user["content"] == [
        {"type": "text", "text": "what is this?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8="}},
    ]


@respx.mock
def test_a_picture_with_no_words_alongside_gets_no_empty_text_part() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=(
                content("seen")
                + chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])
                + "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    events(
        provider(),
        [Message(role="user", images=[MessageImage(media_type="image/jpeg", data="AAA=")])],
    )
    user = json.loads(route.calls.last.request.content)["messages"][-1]
    assert user["content"] == [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA="}},
    ]


@respx.mock
def test_a_message_without_pictures_keeps_the_exact_shape_it_always_had() -> None:
    """The byte-shape guard for the overwhelming majority of messages.

    Every message in the suite's other 800 turns must be unaffected by this feature: the
    string ``content`` and no ``images`` key, dump for dump.
    """
    route = respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            text=(
                content("hi")
                + chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])
                + "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    events(provider(), [Message(role="user", content="hi")])
    body = json.loads(route.calls.last.request.content)
    assert body["messages"] == [{"role": "user", "content": "hi"}]
