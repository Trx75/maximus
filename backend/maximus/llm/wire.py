"""The byte-level plumbing every HTTP provider shares.

``StrataProvider`` used to own the SSE parser; three more providers over three more wire
shapes made it obvious that the parser is not a Strata thing. It is moved here unchanged —
the existing SSE suite (``tests/test_sse_parsing.py``) drives it through the Strata path, so
the move is guarded by tests that were written against real behaviour rather than written
again here.

What is *added* here is only what a second and third engine forced: a line-delimited JSON
reader (Ollama streams one JSON object per line, with no ``data:`` prefix and no ``[DONE]``
sentinel) and one error-body reader that knows the four ways these servers spell a problem.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from .types import FinishReason, MalformedToolCall, Message, ToolCall, Usage

#: An error body goes into a log line and into a UI notice. Neither wants a kilobyte of HTML.
MAX_ERROR_BODY = 500


def openai_message_payload(message: Message) -> dict[str, Any]:
    """One internal ``Message`` onto the OpenAI chat-completions message object (ADR-152).

    Without pictures this is exactly what ``model_dump`` always produced — the shape the whole
    suite has pinned for two years. With pictures, the string content becomes the documented
    content *array*: a text part (kept even when empty only if there is text to carry — an empty
    text part next to a picture is what some servers parse as a real empty turn, and there is
    nothing to say in it) followed by one ``image_url`` part per picture, spelled as a data URL.
    The ``images`` field itself is removed: it is Maximus's provider-neutral carrier, and a
    literal ``images`` key is not vocabulary ``/v1/chat/completions`` was promised to read.

    Lives here for the reason ``iter_sse`` lives here: this is what an OpenAI-shaped request is,
    and both ``strata.py`` and ``openai.py`` speak that shape. Two copies of this rule is how the
    two providers start disagreeing about a payload neither test compares.
    """
    payload = message.model_dump(mode="json", exclude_none=True)
    images = payload.pop("images", None)
    if not images:
        return payload
    parts: list[dict[str, Any]] = []
    content = payload.get("content")
    if isinstance(content, str) and content:
        parts.append({"type": "text", "text": content})
    for image in images:
        parts.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{image['media_type']};base64,{image['data']}"},
            }
        )
    payload["content"] = parts
    return payload


#: What ``iter_sse`` yields for the ``data: [DONE]`` sentinel instead of swallowing it.
#:
#: The sentinel is the only evidence on this wire that the server finished writing. A parser that
#: swallows it leaves the caller unable to tell a stream the server closed from a stream whose
#: socket fell over, which is the difference between a finished answer and half an answer stored
#: as a finished one. Callers recognise it by identity, not by shape.
DONE_CHUNK: dict[str, Any] = {"[done]": True}


async def iter_sse(
    lines: AsyncIterator[str],
) -> AsyncIterator[dict[str, Any]]:
    """Parse Server-Sent Events: multi-line ``data:``, comments, ``[DONE]``, truncated tail.

    The truncated tail matters. A stream whose last event is cut off by a closed socket is a
    stream that produced partial text, and a parser that drops the fragment loses an answer
    the model really wrote (ADR-017 is about what to do with the rest).
    """
    data_lines: list[str] = []
    async for raw in lines:
        line = raw.rstrip("\r")
        if not line:
            payload = _flush(data_lines)
            if payload is None:
                continue
            if payload.strip() == "[DONE]":
                yield DONE_CHUNK
                return
            parsed = loads_dict(payload)
            if parsed is not None:
                yield parsed
            continue
        if line.startswith(":"):
            continue  # keep-alive comment
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        # event:, id:, retry: carry nothing we need today

    tail = _flush(data_lines)
    if tail is not None:
        if tail.strip() == "[DONE]":
            # The sentinel with no blank line after it: the server said it was done, and the
            # socket closed on the same line. That is still the sentinel being said.
            yield DONE_CHUNK
            return
        parsed = loads_dict(tail)
        if parsed is not None:
            yield parsed


async def iter_ndjson(lines: AsyncIterator[str]) -> AsyncIterator[dict[str, Any]]:
    """Parse line-delimited JSON — what Ollama's ``/api/chat`` sends.

    One JSON object per line, no framing, no sentinel: the object carrying ``done: true`` is
    the last one. A line that does not parse is skipped rather than raised, because a partial
    line at the end of a closed socket is the same truncated tail SSE handles above, and the
    caller decides what a stream without ``done`` means.
    """
    async for raw in lines:
        line = raw.strip()
        if not line:
            continue
        parsed = loads_dict(line)
        if parsed is not None:
            yield parsed


def loads_dict(payload: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _flush(data_lines: list[str]) -> str | None:
    if not data_lines:
        return None
    payload = "\n".join(data_lines)
    data_lines.clear()
    return payload


#: Statuses that mean "the request was fine, this moment was not".
#:
#: Every provider used to write ``retryable = status >= 500``, which quietly made the most
#: retryable refusal in the whole set — 429, whose entire purpose is "ask again in a moment" —
#: a final one. ``retryable`` is not decoration: it is what the UI reads to put the person's
#: own words back in the composer and to offer a Retry button (App.tsx keys both on it), so a
#: rate-limited cloud engine reported "this failed" where it should have reported "this can be
#: asked again". 408/409/425 join 429 because they are the other 4xx answers that describe a
#: moment rather than a request; 401/403/404 stay unlisted because those name a setting to fix.
RETRYABLE_STATUSES: frozenset[int] = frozenset({408, 409, 425, 429})


def retryable_status(status: int) -> bool:
    """Whether a refusal is worth another attempt, or is a setting the person has to change."""
    return status >= 500 or status in RETRYABLE_STATUSES


#: The longest wait a ``Retry-After`` header may impose inside one turn. A server can honestly
#: ask for five minutes; holding a voice assistant that long is not what a retry is for — the
#: backoff covers the case where the honest answer is "later".
MAX_RETRY_WAIT_S = 10.0


def retry_wait_s(response: httpx.Response, attempt: int, backoff_s: float) -> float:
    """How long to wait before the next attempt: the server's own number when it gave one.

    ``Retry-After`` is documented in two forms, delta-seconds and an HTTP-date. Only the
    seconds form is read: the date form would be compared against a clock this process has no
    reason to trust, and the ordinary backoff is a good enough answer for that rarer case.
    """
    raw = response.headers.get("retry-after")
    if raw:
        try:
            seconds = float(raw.strip())
        except ValueError:
            seconds = -1.0
        if 0 <= seconds <= MAX_RETRY_WAIT_S:
            return seconds
    return backoff_s * attempt


def safe_url(url: str) -> str:
    """The endpoint as it is safe to put in a sentence: host, port and path, nothing else.

    A provider names the endpoint it failed to reach in a log line *and* in the text the window
    shows — a health detail, a turn error. ``base_url`` is free text with no list of allowed
    values (``settings.ENGINE_FIELDS``), so a person can put a credential in it: the userinfo
    form a corporate proxy is often written with, or an Azure endpoint whose key rides in the
    query string. The log path already scrubs both spellings — ``logging_setup.SECRET_PATTERNS``
    carries a userinfo guard and a ``name=value`` guard — but provider text reaching the window
    never passes through that filter, and a screenshot of a red error box is how a credential
    ends up on a forum. The query goes with the userinfo because the path is what identifies the
    endpoint and the query is where the second spelling lives.

    Never raises: this runs on the path that reports a broken configuration, and a helper there
    must not be the thing that fails.
    """
    try:
        split = urlsplit(url)
    except ValueError:
        return "[an unreadable address]"
    if not split.netloc:
        # Nothing here has the shape ``scheme://…``, so there is no userinfo to strip and no
        # host/port to keep. Hand back what was given rather than inventing a form for it.
        return url
    return urlunsplit((split.scheme, split.netloc.rsplit("@", 1)[-1], split.path, "", ""))


def error_detail(response: httpx.Response) -> str:
    """The server's own words about why it refused, from whichever shape it used.

    Measured on this machine against Ollama 0.34.4 on 2026-10-18: ``POST /api/chat`` answers
    ``{"error": "model 'nope-not-here' not found"}`` — a bare string — while the same failure
    on its OpenAI-compatible ``POST /v1/chat/completions`` answers
    ``{"error": {"message": ..., "type": "not_found_error", "param": null, "code": null}}``.
    One server, two shapes, one reader. Anthropic answers ``{"type": "error", "error":
    {"type": "authentication_error", "message": ...}}`` and Strata
    ``{"error": {"message": "not found"}}``. A reader that only understood one of them would
    report ``http_401`` where it could have said *invalid api key*.
    """
    body = response.text or ""
    parsed = loads_dict(body)
    if parsed is not None:
        for candidate in _error_candidates(parsed):
            text = candidate.strip()
            if text:
                return text[:MAX_ERROR_BODY]
    return body.strip()[:MAX_ERROR_BODY] or f"HTTP {response.status_code}"


def _error_candidates(payload: Mapping[str, Any]) -> list[str]:
    """Every plausible message in an error body, best first."""
    found: list[str] = []
    error = payload.get("error")
    if isinstance(error, str):
        found.append(error)
    elif isinstance(error, Mapping):
        for key in ("message", "type", "code"):
            value = error.get(key)
            if isinstance(value, str):
                found.append(value)
    for key in ("message", "detail", "type"):
        value = payload.get(key)
        if isinstance(value, str):
            found.append(value)
    return found


# ------------------------------------------------------- the OpenAI-shaped stream vocabulary
#
# These four moved out of ``strata.py`` for the same reason the SSE parser did: they describe
# what an OpenAI-shaped completion stream *means*, and Strata, OpenAI itself and Ollama's
# ``/v1`` compatibility layer all send that shape. Two copies of the tool-call validator would
# be two places where "an unparseable call is never executed" could stop being true.


def collect_tool_fragment(store: dict[int, dict[str, str]], frag: Any) -> None:
    """Accumulate one streamed ``tool_calls`` fragment into its index slot."""
    if not isinstance(frag, dict):
        return
    index = int(frag.get("index") or 0)
    slot = store.setdefault(index, {"id": "", "name": "", "arguments": ""})
    if frag.get("id"):
        slot["id"] = str(frag["id"])
    function = frag.get("function") or {}
    if function.get("name"):
        slot["name"] += str(function["name"])
    if function.get("arguments"):
        slot["arguments"] += str(function["arguments"])


def finalize_tool_calls(store: Mapping[int, dict[str, str]]) -> list[ToolCall]:
    """Reassemble and validate. A call we cannot parse is an error, never a guess."""
    calls: list[ToolCall] = []
    for index, slot in sorted(store.items()):
        name = slot["name"].strip()
        raw = slot["arguments"]
        if not name:
            raise MalformedToolCall(f"tool call #{index} has no name", raw=raw)
        if not raw.strip():
            arguments: dict[str, Any] = {}
        else:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise MalformedToolCall(
                    f"tool call {name!r} has invalid JSON arguments: {exc}", raw=raw
                ) from exc
            if not isinstance(parsed, dict):
                raise MalformedToolCall(f"tool call {name!r} arguments are not an object", raw=raw)
            arguments = parsed
        calls.append(
            ToolCall(
                id=slot["id"] or f"call_{index}",
                name=name,
                arguments=arguments,
                raw_arguments=raw,
            )
        )
    return calls


_KNOWN_FINISHES: tuple[FinishReason, ...] = ("stop", "length", "tool_calls")


def map_finish(finish_reason: str | None, had_tool_calls: bool) -> FinishReason:
    """Map the server's finish_reason onto ours. An unrecognised value is an error, not a guess.

    ``length`` outranks a collected tool call. A call whose arguments were cut off by the token
    budget is not a malformed call and not a completed one: it is the budget running out, which
    is the one finish reason the runtime acts on (it makes the turn retryable and tells the
    person which setting to raise). Reporting ``tool_calls`` here throws that signal away.
    """
    if finish_reason == "length":
        return "length"
    if had_tool_calls:
        return "tool_calls"
    if finish_reason is None:
        return "stop"
    if finish_reason in _KNOWN_FINISHES:
        return finish_reason
    return "error"


def usage_from(raw: Mapping[str, Any]) -> Usage:
    return Usage(
        prompt_tokens=raw.get("prompt_tokens"),
        completion_tokens=raw.get("completion_tokens"),
        total_tokens=raw.get("total_tokens"),
    )


def json_or_empty(response: httpx.Response) -> dict[str, Any]:
    try:
        parsed = response.json()
    except (json.JSONDecodeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}
