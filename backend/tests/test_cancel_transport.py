"""Cancellation all the way down to the socket.

ADR-005 says "cancel = close the HTTP stream" and that Strata aborts on client
disconnect. That was measured once against the real server, but the claim lives in *our*
code: if the provider ever leaks a half-read response back to the connection pool, or a
task is cancelled without unwinding the ``async with``, the model keeps generating and
the next turn queues invisibly.

So this test drives the real runtime and the real provider against a real local SSE
server that never stops streaming, and asserts the *server* sees the connection close.
No Strata, no shared inference slot, deterministic.
"""

from __future__ import annotations

import asyncio
import json
from time import monotonic

import pytest

from maximus.agent.runtime import TurnRuntime
from maximus.llm.strata import StrataProvider
from maximus.llm.types import GenerationParams
from maximus.server.bus import EventBus
from tests.conftest import collect, make_runtime, types_of, wait_for, wait_idle

CHUNK = {
    "id": "chatcmpl-endless",
    "object": "chat.completion.chunk",
    "created": 1,
    "model": "fake-endless-model",
    "choices": [{"index": 0, "delta": {"content": "token "}, "finish_reason": None}],
}


class EndlessSseServer:
    """An HTTP server that streams forever and records when the client goes away."""

    def __init__(self) -> None:
        self.requests = 0
        self.chunks_sent = 0
        self.eof_at: float | None = None
        self.write_error: str | None = None
        self._started = monotonic()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.requests += 1
        try:
            if not await reader.readline():  # request line
                return
            headers: dict[str, str] = {}
            while True:
                line = await reader.readline()
                if not line or line in (b"\r\n", b"\n"):
                    break
                name, _, value = line.decode("latin-1").partition(":")
                headers[name.strip().lower()] = value.strip()
            length = int(headers.get("content-length") or 0)
            if length:
                await reader.readexactly(length)

            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
            await writer.drain()

            # The reliable signal that a client aborted is EOF on its write side: a FIN
            # arrives as soon as the socket closes, long before a write would fail.
            async def watch_eof() -> None:
                while await reader.read(4096):
                    pass
                self.eof_at = monotonic()

            eof_task = asyncio.create_task(watch_eof())
            try:
                while True:
                    writer.write(f"data: {json.dumps(CHUNK)}\n\n".encode())
                    await writer.drain()
                    self.chunks_sent += 1
                    await asyncio.sleep(0.05)
            except (ConnectionError, RuntimeError) as exc:
                self.write_error = type(exc).__name__
            finally:
                eof_task.cancel()
                await asyncio.gather(eof_task, return_exceptions=True)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # the client vanished before the request was even parsed
        finally:
            writer.close()


@pytest.fixture
async def sse_server():
    server = EndlessSseServer()
    listener = await asyncio.start_server(server.serve, "127.0.0.1", 0)
    yield server, listener.sockets[0].getsockname()[1]
    listener.close()
    await listener.wait_closed()


async def test_cancel_closes_the_http_stream_the_server_is_streaming_on(
    sse_server, bus: EventBus
):
    server, port = sse_server
    provider = StrataProvider(f"http://127.0.0.1:{port}", model="fake-endless-model")
    runtime = make_runtime(provider, bus, params=GenerationParams(max_tokens=9999))

    turn_id, accepted = await runtime.submit("say something long")
    assert accepted

    # Only cancel a stream that is genuinely in flight.
    await wait_for(lambda: server.chunks_sent >= 2)
    cancelled_at = monotonic()
    assert await runtime.cancel(turn_id, reason="user")
    await wait_idle(runtime)

    await wait_for(lambda: server.eof_at is not None, timeout_s=2.0)
    assert server.eof_at is not None
    latency_ms = (server.eof_at - cancelled_at) * 1000

    # Visible under `pytest -s`: the whole point of this test is a measured bound.
    print(f"cancel -> upstream socket closed in {latency_ms:.0f} ms "
          f"({server.chunks_sent} chunks streamed, write error: {server.write_error})")
    assert latency_ms < 1000, f"the socket stayed open for {latency_ms:.0f} ms after cancel"
    assert server.chunks_sent >= 2, "the server never actually streamed, so nothing was aborted"
    assert "turn.cancelled" in types_of(collect(bus))
    await provider.close()


async def test_a_cancelled_turn_frees_the_runtime_for_the_next_one(sse_server, bus: EventBus):
    """The observable consequence of ADR-005: after a stop, the next question is accepted."""
    server, port = sse_server
    provider = StrataProvider(f"http://127.0.0.1:{port}", model="fake-endless-model")
    runtime: TurnRuntime = make_runtime(provider, bus, params=GenerationParams(max_tokens=9999))

    first, _ = await runtime.submit("first")
    await wait_for(lambda: server.chunks_sent >= 2)
    await runtime.cancel(first)
    await wait_idle(runtime)

    assert runtime.active_turn_id is None
    second, accepted = await runtime.submit("second")
    assert accepted, "a cancelled turn must not leave the single slot occupied"

    # The endless server never finishes, so the proof the second turn is really running is
    # a second connection plus tokens on the bus — then stop it the same way.
    await wait_for(lambda: server.requests >= 2)
    await wait_for(lambda: any(e["type"] == "token.delta" for e in collect(bus)))
    await runtime.cancel(second)
    await wait_idle(runtime)

    terminals = [
        e["type"]
        for e in collect(bus)
        if e["type"] in ("turn.completed", "turn.cancelled", "turn.failed")
    ]
    assert terminals == ["turn.cancelled", "turn.cancelled"], terminals
    assert server.requests == 2, "each turn should hold exactly one upstream connection"
    await provider.close()
