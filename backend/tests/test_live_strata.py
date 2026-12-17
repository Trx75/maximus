"""Live tests against the real Strata server (opt-in: ``pytest -m live``).

These are the only tests that prove the provider matches the running server rather than
my memory of it. They skip — never fail — when Strata is down, and a skip is reported as
a skip.
"""

from __future__ import annotations

import asyncio
from time import monotonic

import httpx
import pytest

from maximus.llm.strata import StrataProvider
from maximus.llm.types import ContentDelta, GenerationParams, Message, StreamEnd

pytestmark = pytest.mark.live

BASE = "http://127.0.0.1:8080"


def _params(max_tokens: int = 128) -> GenerationParams:
    return GenerationParams(max_tokens=max_tokens, temperature=0.0)


async def _server_up() -> bool:
    try:
        async with httpx.AsyncClient(base_url=BASE, timeout=3.0) as client:
            return (await client.get("/health")).status_code == 200
    except httpx.HTTPError:
        return False


@pytest.fixture
async def provider():
    if not await _server_up():
        pytest.skip(f"Strata is not reachable at {BASE} — start it to run live tests")
    instance = StrataProvider(BASE)
    yield instance
    await instance.close()


async def test_live_health_reports_the_real_model(provider):
    snapshot = await provider.health()
    assert snapshot.reachable
    assert snapshot.model, "the server must name the model it serves"
    assert snapshot.max_context and snapshot.max_context > 1000


async def test_live_model_discovery_matches_the_served_id(provider):
    model_id = await provider.resolve_model()
    assert model_id in [m.id for m in await provider.list_models()]


async def test_live_stream_produces_content_and_a_terminal_event(provider):
    events = []
    async for event in provider.stream(
        [Message(role="user", content="Reply with exactly: PONG")], _params()
    ):
        events.append(event)

    content = "".join(e.text for e in events if isinstance(e, ContentDelta))
    assert content.strip(), "expected non-empty assistant text"
    assert isinstance(events[-1], StreamEnd)
    assert events[-1].finish_reason in ("stop", "length")


async def test_live_cancellation_actually_stops_generation(provider):
    """Closing the stream must free the server (measured behaviour, ADR-005).

    The latency is printed, not just bounded: "cancel works" is only useful if we know how
    long the UI has to wait before the next turn can start. /status is server-global, so a
    busy reading can also belong to another client — this measures the *transition*, which
    is what a Stop button needs.
    """
    stream = provider.stream(
        [Message(role="user", content="Write a very long essay about the sea.")],
        _params(max_tokens=2000),
    )
    seen = 0
    async for _event in stream:
        seen += 1
        if seen >= 6:
            break
    await stream.aclose()
    released_at = monotonic()

    async with httpx.AsyncClient(base_url=BASE, timeout=5.0) as client:
        for _ in range(50):
            status = (await client.get("/status")).json()
            if not status.get("busy"):
                ms = (monotonic() - released_at) * 1000
                print(
                    f"disconnect -> /status.busy false after {ms:.0f} ms "
                    f"(server had generated {status.get('generated')} tokens)"
                )
                assert ms < 5000
                return
            await asyncio.sleep(0.1)

    pytest.fail("server still busy 5s after the client disconnected — cancel would not work")
