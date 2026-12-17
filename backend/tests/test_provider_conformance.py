"""What each provider actually puts on the wire, checked against the contract that API documents.

The other three provider suites (`test_llm_anthropic.py`, `test_llm_openai.py`,
`test_llm_ollama.py`) ask "does the provider handle this response?". This one asks the other
half of the question: **"would a server that enforces its own documented request format accept
what this client sent?"** — which no response-parsing test can answer, because a mock that
accepts anything proves nothing about the request.

Each test drives the real provider through `httpx.MockTransport` with a handler that *validates*
the outgoing request and answers 400 with the violations it found, so a non-conforming body
fails the test the way it would fail at the server — with a named complaint, not silence.

What the validators encode, and where that came from (all read on 2026-10-18/19, not remembered):

* **Anthropic** — `platform.claude.com/docs/en/api/messages`: required `model`, `messages`,
  `max_tokens`; "there is no `system` role for input messages"; consecutive same-role turns are
  combined; `tool_result` must sit in the user turn following the `tool_use` and carry a matching
  `tool_use_id`; a client tool is `{name, description, input_schema}` with `input_schema.type`
  `"object"` and `name` matching `^[a-zA-Z0-9_-]{1,128}$`; `thinking.budget_tokens` must be
  `>= 1024` and `< max_tokens`.
* **OpenAI** — `openai/openai-openapi` `openapi.yaml`, `CreateChatCompletionRequest`: required
  `model`, `messages`; `ChatCompletionRequestToolMessage` requires `role`, `content` **and**
  `tool_call_id`; `ChatCompletionRequestAssistantMessage` requires only `role`; `max_tokens` is
  marked `deprecated: true` in favour of `max_completion_tokens`.
* **Ollama** — `docs.ollama.com/api/chat`: required `model`, `messages`; `options` supports
  `seed`, `temperature`, `top_k`, `top_p`, `min_p`, `stop`, `num_ctx`, `num_predict` and *allows
  extra keys*; `think` is a **top-level** field, not an option; a tool is
  `{type: "function", function: {name, description, parameters}}`.

The negative tests at the end are not decoration: they feed each validator a body it must
refuse, because a validator that accepts everything would make every conformance test above
pass for the wrong reason.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from functools import partial
from typing import Any

import httpx
import pytest

from maximus.llm.anthropic import ANTHROPIC_VERSION, AnthropicProvider
from maximus.llm.ollama import OllamaProvider
from maximus.llm.openai import CustomProvider, OpenAIProvider
from maximus.llm.types import (
    GenerationParams,
    MalformedToolCall,
    Message,
    ProviderError,
)

# --------------------------------------------------------------------- the conversation

SYSTEM = "You are Maximus. Answer briefly."
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command in the working directory.",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    }
]

#: A transcript with every shape the runtime can produce: a system prompt, a user turn, an
#: assistant turn that both spoke and called a tool, the tool result, and the user turn that
#: follows it. The last one is the case the Anthropic conversion has to fold — a tool result and
#: a fresh user message both land on the user side.
def transcript() -> list[Message]:
    return [
        Message(role="system", content=SYSTEM),
        Message(role="user", content="what is in /tmp?"),
        Message(
            role="assistant",
            content="Let me look.",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "run_command", "arguments": '{"command": "ls /tmp"}'},
                }
            ],
        ),
        Message(role="tool", tool_call_id="call_1", name="run_command", content="a.txt  b.txt"),
        Message(role="user", content="and in /var?"),
    ]


def params(**overrides: Any) -> GenerationParams:
    base: dict[str, Any] = {
        "model": "conformance-model",
        "max_tokens": 8192,
        "temperature": 0.6,
        "tools": TOOLS,
    }
    base.update(overrides)
    return GenerationParams(**base)


# ----------------------------------------------------------------------- the instrument

Violation = str


def strict_handler(
    validate: Callable[[httpx.Request, dict[str, Any]], list[Violation]],
    answer: Callable[[httpx.Request], httpx.Response],
    seen: list[httpx.Request],
) -> Callable[[httpx.Request], httpx.Response]:
    """A transport handler that refuses a non-conforming request the way a server would."""

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content.decode("utf-8"))
        problems = validate(request, body)
        if problems:
            return httpx.Response(
                400,
                json={"error": {"message": "non-conforming request: " + "; ".join(problems)}},
            )
        return answer(request)

    return handle


def client_for(
    base_url: str,
    handler: Callable[[httpx.Request], httpx.Response],
    headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    """A client on a mock transport.

    The headers have to be named here: a provider given a `client` does not add its own
    (it sets them on the client it builds itself — see
    ``test_the_client_each_provider_builds_carries_its_documented_headers``), so a test that
    forgot them would be measuring the harness, not the provider.
    """
    return httpx.AsyncClient(
        base_url=base_url, headers=headers or {}, transport=httpx.MockTransport(handler)
    )


def sse(events: list[dict[str, Any]]) -> httpx.Response:
    body = "".join(f"event: {e.get('type', 'message')}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)


def ndjson(lines: list[dict[str, Any]]) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "application/x-ndjson"},
        text="".join(json.dumps(line) + "\n" for line in lines),
    )


async def drain(provider: Any) -> list[Any]:
    return [event async for event in provider.stream(transcript(), params())]


# ------------------------------------------------------------------- Anthropic contract

#: The fields the Messages API documents on a request. `temperature`, `top_p` and `top_k` are not
#: in the sampled page of the reference but are long-standing sampling parameters, so they are
#: allowed here rather than flagged; anything else is a field this client invented.
_ANTHROPIC_ALLOWED = {
    "model",
    "messages",
    "system",
    "max_tokens",
    "stop_sequences",
    "stream",
    "temperature",
    "top_p",
    "top_k",
    "tools",
    "tool_choice",
    "thinking",
    "metadata",
}
_ANTHROPIC_BLOCK_TYPES = {
    "text",
    "image",
    "document",
    "thinking",
    "redacted_thinking",
    "tool_use",
    "tool_result",
}
_TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")


def anthropic_violations(request: httpx.Request, body: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    if request.url.path != "/v1/messages":
        problems.append(f"path is {request.url.path}, expected /v1/messages")
    if request.headers.get("anthropic-version") != ANTHROPIC_VERSION:
        problems.append(f"anthropic-version header is {request.headers.get('anthropic-version')!r}")
    if not request.headers.get("x-api-key"):
        problems.append("x-api-key header missing")

    for key in sorted(set(body) - _ANTHROPIC_ALLOWED):
        problems.append(f"undocumented top-level field {key!r}")
    for key in ("model", "messages", "max_tokens"):
        if key not in body:
            problems.append(f"required field {key!r} missing")

    messages = body.get("messages") or []
    for index, message in enumerate(messages):
        role = message.get("role")
        if role not in ("user", "assistant"):
            # The reference is explicit: "there is no `system` role for input messages".
            problems.append(f"messages[{index}].role is {role!r}")
        content = message.get("content")
        if isinstance(content, str):
            continue
        if not isinstance(content, list) or not content:
            problems.append(f"messages[{index}].content is neither a string nor a block list")
            continue
        for block in content:
            kind = block.get("type")
            if kind not in _ANTHROPIC_BLOCK_TYPES:
                problems.append(f"messages[{index}] has a {kind!r} block")
            if kind == "tool_use":
                if not block.get("id") or not block.get("name"):
                    problems.append(f"messages[{index}] tool_use block has no id or name")
                if not isinstance(block.get("input"), dict):
                    problems.append(f"messages[{index}] tool_use.input is not an object")
            if kind == "tool_result" and not block.get("tool_use_id"):
                problems.append(f"messages[{index}] tool_result block has no tool_use_id")

    # Documented: consecutive same-role turns are combined. A client that sends two turns of one
    # role is asking the server to do the folding this client should have done.
    for index in range(1, len(messages)):
        if messages[index].get("role") == messages[index - 1].get("role"):
            problems.append(f"messages[{index - 1}] and messages[{index}] repeat a role")

    # Documented: every tool_use must be answered by a tool_result in the following user turn.
    for index, message in enumerate(messages):
        calls = [
            block.get("id")
            for block in (message.get("content") or [])
            if isinstance(block, dict) and block.get("type") == "tool_use"
        ]
        if not calls:
            continue
        following = messages[index + 1] if index + 1 < len(messages) else None
        answered = {
            block.get("tool_use_id")
            for block in ((following or {}).get("content") or [])
            if isinstance(block, dict) and block.get("type") == "tool_result"
        }
        for call_id in calls:
            if call_id not in answered:
                problems.append(f"tool_use {call_id!r} has no tool_result in the next user turn")

    for tool in body.get("tools") or []:
        name = tool.get("name")
        if not isinstance(name, str) or not _TOOL_NAME.match(name):
            problems.append(f"tool name {name!r} does not match ^[a-zA-Z0-9_-]{{1,128}}$")
        if "type" in tool:
            problems.append(
                f"tool {name!r} carries a {tool['type']!r} wrapper this API does not take"
            )
        schema = tool.get("input_schema")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            problems.append(f"tool {name!r} has no input_schema of type object")

    thinking = body.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") == "enabled":
        budget = thinking.get("budget_tokens")
        if not isinstance(budget, int) or budget < 1024:
            problems.append(f"thinking.budget_tokens {budget!r} is below the documented 1024 floor")
        elif budget >= body.get("max_tokens", 0):
            problems.append(f"thinking.budget_tokens {budget} is not below max_tokens")
        if body.get("temperature") not in (None, 1):
            problems.append(f"temperature {body['temperature']} sent while thinking is enabled")
        if "top_p" in body:
            problems.append("top_p sent while thinking is enabled")
    return problems


def anthropic_answer(request: httpx.Request) -> httpx.Response:
    return sse(
        [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_conf",
                    "role": "assistant",
                    "usage": {"input_tokens": 40, "output_tokens": 1},
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "two files"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 3},
            },
            {"type": "message_stop"},
        ]
    )


# ---------------------------------------------------------------------- OpenAI contract

_OPENAI_ALLOWED = {
    "model",
    "messages",
    "max_tokens",
    "max_completion_tokens",
    "temperature",
    "top_p",
    "stop",
    "stream",
    "stream_options",
    "tools",
    "tool_choice",
    "reasoning_effort",
    "n",
    "seed",
    "presence_penalty",
    "frequency_penalty",
    "response_format",
    "user",
}


def openai_violations(
    request: httpx.Request, body: dict[str, Any], *, require_auth: bool = True
) -> list[str]:
    problems: list[str] = []
    if request.url.path != "/v1/chat/completions":
        problems.append(f"path is {request.url.path}, expected /v1/chat/completions")
    # The `custom` engine may point at a LAN server that takes no key at all, so the header
    # requirement is a switch and not an assumption baked into the contract.
    if require_auth and not request.headers.get("authorization", "").startswith("Bearer "):
        problems.append("Authorization: Bearer header missing")

    for key in sorted(set(body) - _OPENAI_ALLOWED):
        problems.append(f"undocumented top-level field {key!r}")
    for key in ("model", "messages"):
        if key not in body:
            problems.append(f"required field {key!r} missing")

    for index, message in enumerate(body.get("messages") or []):
        role = message.get("role")
        if role not in ("developer", "system", "user", "assistant", "tool"):
            problems.append(f"messages[{index}].role is {role!r}")
        if role == "tool":
            # Confirmed from the spec: ChatCompletionRequestToolMessage requires role, content
            # and tool_call_id — a `null` dropped by `exclude_none` is a 400, not an omission.
            for key in ("content", "tool_call_id"):
                if key not in message:
                    problems.append(f"tool message {index} is missing the required {key!r}")
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            if not call.get("id"):
                problems.append(f"messages[{index}].tool_calls entry has no id")
            if not function.get("name"):
                problems.append(f"messages[{index}].tool_calls entry has no function.name")
            if not isinstance(function.get("arguments"), str):
                problems.append(f"messages[{index}].tool_calls arguments is not a JSON string")

    for tool in body.get("tools") or []:
        if tool.get("type") != "function":
            problems.append(f"tool {tool.get('name')!r} is not type function")
        function = tool.get("function") or {}
        if not function.get("name") or not isinstance(function.get("parameters"), dict):
            problems.append(f"tool {tool.get('name')!r} has no name/parameters")

    if "stream_options" in body and not body.get("stream"):
        problems.append("stream_options sent without stream: true")
    if body.get("max_tokens") is not None and body.get("max_completion_tokens") is not None:
        problems.append("both max_tokens and max_completion_tokens sent")
    return problems


def openai_answer(request: httpx.Request) -> httpx.Response:
    return sse(
        [
            {
                "id": "c1",
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": "two"}}],
            },
            {
                "id": "c1",
                "choices": [{"index": 0, "delta": {"content": " files"}, "finish_reason": "stop"}],
            },
            {
                "id": "c1",
                "choices": [],
                "usage": {"prompt_tokens": 40, "completion_tokens": 3, "total_tokens": 43},
            },
            {"data": "[DONE]"},
        ]
    )


# ---------------------------------------------------------------------- Ollama contract

_OLLAMA_ALLOWED = {"model", "messages", "tools", "format", "options", "stream", "think"}
#: Documented option keys. The reference says `options` *allows extra keys*, so an unknown option
#: is not listed as a violation — which is exactly why the test below checks the generation budget
#: is spelled `num_predict` rather than silently ignored.
_OLLAMA_OPTIONS = {
    "seed",
    "temperature",
    "top_k",
    "top_p",
    "min_p",
    "stop",
    "num_ctx",
    "num_predict",
}


def ollama_violations(request: httpx.Request, body: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    if request.url.path != "/api/chat":
        problems.append(f"path is {request.url.path}, expected /api/chat")

    for key in sorted(set(body) - _OLLAMA_ALLOWED):
        problems.append(f"undocumented top-level field {key!r}")
    for key in ("model", "messages"):
        if key not in body:
            problems.append(f"required field {key!r} missing")

    for index, message in enumerate(body.get("messages") or []):
        role = message.get("role")
        if role not in ("system", "user", "assistant", "tool"):
            problems.append(f"messages[{index}].role is {role!r}")
        if role == "tool" and "content" not in message:
            # The documented message object has `role`, `content`, `images`, `tool_calls` — a
            # tool-result message carries no `tool_call_id` on this API (docs.ollama.com/api/chat,
            # read 2026-10-19). The provider sends one anyway for its own pairing, which the
            # server ignores; requiring it here would be a contract this API does not have.
            problems.append(f"tool message {index} is missing content")
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            if not function.get("name"):
                problems.append(f"messages[{index}].tool_calls entry has no function.name")
            # The native API takes arguments as an object; the OpenAI shape's JSON *string* is not
            # what this endpoint documents.
            arguments = function.get("arguments")
            if "arguments" in function and not isinstance(arguments, (dict, type(None))):
                problems.append(
                    f"messages[{index}].tool_calls arguments is {type(arguments).__name__}, "
                    "this API documents an object"
                )

    for tool in body.get("tools") or []:
        if tool.get("type") != "function":
            problems.append(f"tool {tool.get('name')!r} is not type function")
        function = tool.get("function") or {}
        if not function.get("name") or not isinstance(function.get("parameters"), dict):
            problems.append(f"tool {tool.get('name')!r} has no name/parameters")

    options = body.get("options") or {}
    if "num_predict" not in options and "max_tokens" in options:
        problems.append("options.max_tokens is not a documented key — the budget is num_predict")
    return problems


def ollama_answer(request: httpx.Request) -> httpx.Response:
    return ndjson(
        [
            {"model": "m", "message": {"role": "assistant", "content": "two"}},
            {"model": "m", "message": {"role": "assistant", "content": " files"}},
            {
                "model": "m",
                "message": {"role": "assistant"},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 40,
                "eval_count": 3,
                "prompt_eval_duration": 200_000_000,
                "eval_duration": 100_000_000,
            },
        ]
    )


# --------------------------------------------------------------------------- the tests


@pytest.mark.asyncio
async def test_anthropic_request_is_accepted_by_its_own_documented_contract() -> None:
    seen: list[httpx.Request] = []
    client = client_for(
        "https://api.anthropic.com/v1",
        strict_handler(anthropic_violations, anthropic_answer, seen),
        {"anthropic-version": ANTHROPIC_VERSION, "x-api-key": "sk-test"},
    )
    provider = AnthropicProvider(
        "https://api.anthropic.com/v1", api_key="sk-test", model="claude-test", client=client
    )
    events = await drain(provider)
    await provider.close()

    assert len(seen) == 1, "one request per turn"
    body = json.loads(seen[0].content.decode("utf-8"))
    # The system prompt is a top-level field, not a role, and no `tool` role survives conversion.
    assert body["system"] == SYSTEM
    roles = [m["role"] for m in body["messages"]]
    assert roles == ["user", "assistant", "user"], roles
    assert "max_tokens" in body and body["max_tokens"] == 8192

    kinds = [block["type"] for m in body["messages"] for block in m["content"]]
    assert "tool_use" in kinds and "tool_result" in kinds
    # The tool result and the following user message share one folded user turn.
    assert kinds.count("tool_result") == 1

    assert [type(e).__name__ for e in events] == ["ContentDelta", "StreamEnd"]
    assert events[0].text == "two files"
    assert events[-1].finish_reason == "stop"
    assert events[-1].usage is not None and events[-1].usage.prompt_tokens == 40


@pytest.mark.asyncio
async def test_anthropic_thinking_budget_stays_inside_max_tokens() -> None:
    # RETOLD by ADR-179's A11, which took thinking OFF on tool-carrying calls (this build
    # cannot replay the signed thinking blocks Anthropic's tool protocol wants back there —
    # that posture is pinned in tests/test_llm_anthropic.py, 41→43). The arithmetic this test
    # exists for — 1024 <= budget < max_tokens, temperature forced to 1, no top_p — is
    # unchanged; what moved is WHERE it can be measured: the one call shape that still carries
    # a thinking block is a call without tools, so the fixture is a plain transcript and
    # params without tools. The contract being judged is still the vendor's, not my opinion.
    seen: list[httpx.Request] = []
    client = client_for(
        "https://api.anthropic.com/v1",
        strict_handler(anthropic_violations, anthropic_answer, seen),
        {"anthropic-version": ANTHROPIC_VERSION, "x-api-key": "sk-test"},
    )
    provider = AnthropicProvider(
        "https://api.anthropic.com/v1", api_key="sk-test", model="claude-test", client=client
    )
    events = [
        event
        async for event in provider.stream(
            [Message(role="system", content=SYSTEM), Message(role="user", content="plan a trip")],
            params(reasoning_effort="high", tools=[]),
        )
    ]
    await provider.close()

    body = json.loads(seen[0].content.decode("utf-8"))
    budget = body["thinking"]["budget_tokens"]
    assert 1024 <= budget < body["max_tokens"]
    assert body["temperature"] == 1
    assert "top_p" not in body
    assert events


@pytest.mark.asyncio
async def test_anthropic_tool_round_with_effort_carries_no_thinking() -> None:
    # A11's posture at the CONTRACT tier: the strict handler answers 400 to a non-conforming
    # body, so a green stream here says the vendor's documented contract accepts exactly the
    # shape this build now sends — reasoning effort DECLINED to a thinking block on a round
    # that carries tools. The absence is pinned at the module tier too; this tier is the one
    # that knows what the real API refuses, which is why the pairing lives here.
    seen: list[httpx.Request] = []
    client = client_for(
        "https://api.anthropic.com/v1",
        strict_handler(anthropic_violations, anthropic_answer, seen),
        {"anthropic-version": ANTHROPIC_VERSION, "x-api-key": "sk-test"},
    )
    provider = AnthropicProvider(
        "https://api.anthropic.com/v1", api_key="sk-test", model="claude-test", client=client
    )
    events = [
        event
        async for event in provider.stream(transcript(), params(reasoning_effort="high"))
    ]
    await provider.close()

    body = json.loads(seen[0].content.decode("utf-8"))
    assert "thinking" not in body
    assert body["temperature"] == 0.6  # not thinking: the picker's own temperature stands
    assert events


@pytest.mark.asyncio
async def test_openai_request_is_accepted_by_its_own_documented_contract() -> None:
    seen: list[httpx.Request] = []
    client = client_for(
        "https://api.openai.com/v1",
        strict_handler(openai_violations, openai_answer, seen),
        {"Authorization": "Bearer sk-test"},
    )
    provider = OpenAIProvider(
        "https://api.openai.com/v1", api_key="sk-test", model="gpt-test", client=client
    )
    events = await drain(provider)
    await provider.close()

    body = json.loads(seen[0].content.decode("utf-8"))
    assert [m["role"] for m in body["messages"]] == ["system", "user", "assistant", "tool", "user"]
    tool_message = next(m for m in body["messages"] if m["role"] == "tool")
    assert "content" in tool_message and tool_message["tool_call_id"] == "call_1"
    assert body["stream"] is True and body["stream_options"] == {"include_usage": True}

    assert [type(e).__name__ for e in events] == ["ContentDelta", "ContentDelta", "StreamEnd"]
    assert events[-1].usage is not None and events[-1].usage.total_tokens == 43


@pytest.mark.asyncio
async def test_openai_switches_to_max_completion_tokens_once_when_refused() -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if "max_tokens" in body:
            return httpx.Response(
                400,
                json={"error": {"message": "Unsupported parameter: 'max_tokens' is not supported"}},
            )
        return openai_answer(request)

    client = client_for(
        "https://api.openai.com/v1",
        strict_handler(openai_violations, answer, seen),
        {"Authorization": "Bearer sk-test"},
    )
    provider = OpenAIProvider(
        "https://api.openai.com/v1", api_key="sk-test", model="o-test", client=client
    )
    events = await drain(provider)
    await provider.close()

    bodies = [json.loads(r.content.decode("utf-8")) for r in seen]
    assert len(bodies) == 2, bodies
    assert "max_tokens" in bodies[0] and "max_completion_tokens" not in bodies[0]
    assert "max_completion_tokens" in bodies[1] and "max_tokens" not in bodies[1], (
        "the retry must not carry the parameter the server just refused"
    )
    assert events[-1].finish_reason == "stop"


@pytest.mark.asyncio
async def test_ollama_request_is_accepted_by_its_own_documented_contract() -> None:
    seen: list[httpx.Request] = []
    client = client_for(
        "http://127.0.0.1:11434", strict_handler(ollama_violations, ollama_answer, seen)
    )
    provider = OllamaProvider("http://127.0.0.1:11434", model="llama-test", client=client)
    events = await drain(provider)
    await provider.close()

    body = json.loads(seen[0].content.decode("utf-8"))
    assert [m["role"] for m in body["messages"]] == ["system", "user", "assistant", "tool", "user"]
    tool_message = next(m for m in body["messages"] if m["role"] == "tool")
    assert tool_message["content"] == "a.txt  b.txt" and tool_message["tool_call_id"] == "call_1"
    assistant = next(m for m in body["messages"] if m["role"] == "assistant")
    # The internal transcript is OpenAI-shaped, whose wire carries a JSON *string* here. This
    # endpoint documents an object, so the provider converts — a replayed tool call that stayed
    # a string is the second-turn break this pins shut.
    assert assistant["tool_calls"][0]["function"]["arguments"] == {"command": "ls /tmp"}
    assert body["options"]["num_predict"] == 8192

    assert [type(e).__name__ for e in events] == ["ContentDelta", "ContentDelta", "StreamEnd"]
    assert events[-1].finish_reason == "stop"
    assert events[-1].usage is not None and events[-1].usage.total_tokens == 43


@pytest.mark.asyncio
async def test_custom_engine_is_held_to_the_same_openai_contract() -> None:
    seen: list[httpx.Request] = []
    base = "http://127.0.0.1:8081/v1"
    # `require_auth=False`: a custom endpoint on the LAN may legitimately take no key, and the
    # provider sends no header when none is configured. Everything else about the body is held
    # to the same contract as api.openai.com.
    validate = partial(openai_violations, require_auth=False)
    client = client_for(base, strict_handler(validate, openai_answer, seen))
    provider = CustomProvider(base, api_key="", model="local", client=client)
    events = await drain(provider)
    await provider.close()

    assert seen[0].url.path == "/v1/chat/completions"
    assert not seen[0].headers.get("authorization"), "no key configured, no Authorization header"
    assert events[-1].finish_reason == "stop"


@pytest.mark.asyncio
async def test_the_client_each_provider_builds_carries_its_documented_headers() -> None:
    """The auth headers are part of the contract too — and they live on the client, not the request.

    Every test above injects a client, which means it cannot see the headers the provider would
    have set on the one it builds itself. This one builds each provider for real (no transport,
    so no request leaves) and reads the headers back off the client it made.
    """
    anthropic = AnthropicProvider("https://api.anthropic.com/v1", api_key="sk-test", model="m")
    assert anthropic._client.headers.get("anthropic-version") == ANTHROPIC_VERSION
    assert anthropic._client.headers.get("x-api-key") == "sk-test"
    await anthropic.close()

    openai = OpenAIProvider("https://api.openai.com/v1", api_key="sk-test", model="m")
    assert openai._client.headers.get("authorization") == "Bearer sk-test"
    await openai.close()

    # No key configured is not a broken request: the header is absent rather than empty, and
    # httpx's own default headers stay intact.
    custom = CustomProvider("http://127.0.0.1:8081/v1", api_key="", model="m")
    assert "authorization" not in custom._client.headers
    await custom.close()

    ollama = OllamaProvider("http://127.0.0.1:11434", model="m")
    assert "authorization" not in ollama._client.headers, "Ollama needs no key by default"
    await ollama.close()

    proxied = OllamaProvider("http://127.0.0.1:11434", model="m", api_key="proxy-key")
    assert proxied._client.headers.get("authorization") == "Bearer proxy-key"
    await proxied.close()


# ------------------------------------------------- the fields each API says how to ask again

OLLAMA_BASE = "http://127.0.0.1:11434"


@pytest.mark.parametrize(("effort", "expect"), [("high", True), ("low", True), ("none", False)])
@pytest.mark.asyncio
async def test_ollama_asks_for_thinking_the_way_its_api_spells_it(
    effort: str, expect: bool
) -> None:
    """`think` is a top-level field on this API, not an `options` key.

    An unknown key inside `options` is accepted and ignored — so putting the effort there would
    have been the silent kind of wrong: every request honoured, no thinking ever.
    """
    seen: list[httpx.Request] = []
    client = client_for(OLLAMA_BASE, strict_handler(ollama_violations, ollama_answer, seen))
    provider = OllamaProvider(OLLAMA_BASE, model="llama-test", client=client)
    events: list[Any] = [
        event async for event in provider.stream(transcript(), params(reasoning_effort=effort))
    ]
    await provider.close()

    body = json.loads(seen[0].content.decode("utf-8"))
    assert body["think"] is expect, body
    assert "reasoning_effort" not in body and "reasoning_effort" not in (body.get("options") or {})
    assert events[-1].finish_reason == "stop"


@pytest.mark.asyncio
async def test_ollama_sends_no_think_field_when_the_effort_is_auto() -> None:
    seen: list[httpx.Request] = []
    client = client_for(OLLAMA_BASE, strict_handler(ollama_violations, ollama_answer, seen))
    provider = OllamaProvider(OLLAMA_BASE, model="llama-test", client=client)
    await drain(provider)  # params() leaves reasoning_effort unset
    await provider.close()

    body = json.loads(seen[0].content.decode("utf-8"))
    assert "think" not in body, "no field is the only way to ask for the model's own default"


@pytest.mark.asyncio
async def test_a_replayed_tool_call_that_does_not_parse_is_refused_before_the_socket() -> None:
    """The conversion is not best-effort: a broken argument blob never reaches a server."""
    seen: list[httpx.Request] = []
    client = client_for(OLLAMA_BASE, strict_handler(ollama_violations, ollama_answer, seen))
    provider = OllamaProvider(OLLAMA_BASE, model="llama-test", client=client)
    broken = transcript()
    broken[2].tool_calls = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "run_command", "arguments": "{oops"},
        }
    ]
    with pytest.raises(MalformedToolCall):
        [event async for event in provider.stream(broken, params())]
    await provider.close()

    assert seen == [], "the refusal happens in conversion, before any request is made"


@pytest.mark.asyncio
async def test_a_rate_limited_refusal_is_asked_again_and_still_reports_as_retryable() -> None:
    """429 is the refusal whose whole meaning is "ask again", and it used to be final.

    `retryable` is what the UI reads to put the person's own words back in the composer and to
    offer a Retry button, so a rate limit reported as a final failure told the user the turn was
    over when the server had said the opposite.
    """
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(
                429,
                headers={"retry-after": "0"},
                json={"error": {"message": "rate limit exceeded"}},
            )
        return strict_handler(openai_violations, openai_answer, [])(request)

    client = client_for(
        "https://api.openai.com/v1", handler, {"Authorization": "Bearer sk-test"}
    )
    provider = OpenAIProvider(
        "https://api.openai.com/v1", api_key="sk-test", model="gpt-test", client=client
    )
    events = await drain(provider)
    await provider.close()

    assert len(seen) == 2, "the rate limit was retried"
    assert events[-1].finish_reason == "stop", "and the answer arrived"


@pytest.mark.asyncio
async def test_a_rate_limit_that_outlasts_the_retries_is_reported_as_something_to_retry() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            429,
            headers={"retry-after": "0"},
            json={"error": {"message": "rate limit exceeded"}},
        )

    client = client_for("https://api.openai.com/v1", handler, {"Authorization": "Bearer sk-test"})
    provider = OpenAIProvider(
        "https://api.openai.com/v1",
        api_key="sk-test",
        model="gpt-test",
        max_retries=1,
        client=client,
    )
    with pytest.raises(ProviderError) as raised:
        await drain(provider)
    await provider.close()

    assert raised.value.code == "http_429"
    assert raised.value.retryable is True, "the UI owes the person a Retry affordance here"
    assert len(seen) == 2, "one attempt plus the configured retry, no more"


@pytest.mark.asyncio
async def test_stream_options_is_dropped_once_when_a_compatible_server_refuses_it() -> None:
    """`stream_options` is an OpenAI extension, not part of the shape every server implements.

    Losing the token figures is the cheaper half of this trade; losing the answer is not.
    """
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(request)
        if "stream_options" in body:
            return httpx.Response(
                400, json={"error": {"message": "Unsupported parameter: 'stream_options'"}}
            )
        answer = strict_handler(
            partial(openai_violations, require_auth=False), openai_answer, []
        )
        return answer(request)

    base = "http://127.0.0.1:8081/v1"
    client = client_for(base, handler)
    provider = CustomProvider(base, api_key="", model="local", client=client)
    events = await drain(provider)
    await provider.close()

    bodies = [json.loads(r.content.decode("utf-8")) for r in seen]
    assert len(bodies) == 2, bodies
    assert "stream_options" in bodies[0] and "stream_options" not in bodies[1], (
        "the retry must not carry the parameter the server just refused"
    )
    assert events[-1].finish_reason == "stop"


# ------------------------------------------------- the instrument proves it can refuse


def _anthropic_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "claude-test",
        "max_tokens": 8192,
        "messages": [{"role": "user", "content": "hi"}],
    }
    body.update(overrides)
    return body


def _request(path: str = "/v1/messages", headers: dict[str, str] | None = None) -> httpx.Request:
    return httpx.Request(
        "POST",
        f"https://api.anthropic.com{path}",
        headers={"anthropic-version": ANTHROPIC_VERSION, "x-api-key": "sk-test", **(headers or {})},
    )


def test_the_anthropic_validator_refuses_a_body_that_breaks_the_contract() -> None:
    # Each of these is a mistake a refactor could plausibly make, and each must be caught.
    assert "required field 'max_tokens' missing" in anthropic_violations(
        _request(), _anthropic_body(max_tokens=None) | {}
    ) or "required field 'max_tokens' missing" in anthropic_violations(
        _request(), {k: v for k, v in _anthropic_body().items() if k != "max_tokens"}
    )
    system_role = _anthropic_body(
        messages=[{"role": "system", "content": "x"}, {"role": "user", "content": "y"}]
    )
    assert any("no system role" in p or "role is 'system'" in p for p in anthropic_violations(
        _request(), system_role
    ))
    assert any("repeat a role" in p for p in anthropic_violations(
        _request(),
        _anthropic_body(messages=[
            {"role": "user", "content": [{"type": "text", "text": "a"}]},
            {"role": "user", "content": [{"type": "text", "text": "b"}]},
        ]),
    ))
    assert any("no tool_result" in p for p in anthropic_violations(
        _request(),
        _anthropic_body(messages=[
            {"role": "user", "content": [{"type": "text", "text": "a"}]},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_1", "name": "run_command", "input": {}}
            ]},
        ]),
    ))
    assert any("input_schema" in p for p in anthropic_violations(
        _request(),
        _anthropic_body(tools=[{"type": "function", "function": {"name": "run_command"}}]),
    ))
    assert any("1024" in p for p in anthropic_violations(
        _request(), _anthropic_body(thinking={"type": "enabled", "budget_tokens": 512})
    ))
    assert any("not below max_tokens" in p for p in anthropic_violations(
        _request(), _anthropic_body(thinking={"type": "enabled", "budget_tokens": 8192})
    ))
    assert any(
        "path is" in p for p in anthropic_violations(_request("/messages"), _anthropic_body())
    )
    # And it accepts the conforming body: the refusals above are not a validator that refuses all.
    assert anthropic_violations(_request(), _anthropic_body()) == []


def test_the_openai_validator_refuses_a_body_that_breaks_the_contract() -> None:
    request = httpx.Request(
        "POST", "https://api.openai.com/v1/chat/completions", headers={"authorization": "Bearer sk"}
    )
    base: dict[str, Any] = {"model": "gpt-test", "messages": [{"role": "user", "content": "hi"}]}

    assert any("tool message" in p and "content" in p for p in openai_violations(
        request, {**base, "messages": [{"role": "tool", "tool_call_id": "c1"}]}
    ))
    assert any("tool message" in p and "tool_call_id" in p for p in openai_violations(
        request, {**base, "messages": [{"role": "tool", "content": "x"}]}
    ))
    assert any("undocumented" in p for p in openai_violations(request, {**base, "top_k": 5}))
    assert any("both max_tokens" in p for p in openai_violations(
        request, {**base, "max_tokens": 10, "max_completion_tokens": 10}
    ))
    assert openai_violations(request, base) == []


def test_the_ollama_validator_refuses_a_body_that_breaks_the_contract() -> None:
    request = httpx.Request("POST", "http://127.0.0.1:11434/api/chat")
    base: dict[str, Any] = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}

    assert any("num_predict" in p for p in ollama_violations(
        request, {**base, "options": {"max_tokens": 512}}
    ))
    assert any("documents an object" in p for p in ollama_violations(
        request,
        {**base, "messages": [
            {"role": "assistant", "tool_calls": [
                {"id": "c1", "function": {"name": "f", "arguments": '{"a": 1}'}}
            ]}
        ]},
    ))
    assert any("path is" in p for p in ollama_violations(
        httpx.Request("POST", "http://127.0.0.1:11434/v1/chat/completions"), base
    ))
    assert ollama_violations(request, base) == []
