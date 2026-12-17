"""The provider interface.

The agent runtime depends on this protocol alone, so a future llama.cpp, Ollama or
cloud provider plugs in without touching conversation state, tools or the UI.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Protocol, runtime_checkable

from .types import GenerationParams, HealthSnapshot, Message, ModelInfo, PerfSnapshot, StreamEvent


@runtime_checkable
class LLMProvider(Protocol):
    async def health(self) -> HealthSnapshot: ...

    async def metrics(self) -> PerfSnapshot:
        """What the server says about itself and its machine. Never raises.

        Part of the interface rather than an optional extra, because the performance panel is
        drawn from this alone and a provider that cannot answer has to say so in the frame
        (``reachable``/``detail``) instead of leaving the UI with no frame at all — which is
        indistinguishable from a backend that never polls.
        """
        ...

    async def list_models(self) -> list[ModelInfo]: ...

    async def resolve_model(self) -> str: ...

    def stream(
        self, messages: list[Message], params: GenerationParams
    ) -> AsyncGenerator[StreamEvent]:
        """An open stream, not merely an iterable of events.

        ``AsyncGenerator`` rather than ``AsyncIterator`` because the caller is entitled to close
        it: a turn cancelled mid-sentence is the ordinary case in a voice assistant, and a stream
        left to the garbage collector is an HTTP response left open behind it. Every
        implementation here is an ``async def`` generator already, so the wider type was a promise
        the interface made without meaning it — and the reason ``complete()`` cannot say
        ``async with contextlib.aclosing(...)`` against an ``AsyncIterator``.
        """
        ...

    async def complete(self, messages: list[Message], params: GenerationParams) -> str: ...

    async def close(self) -> None: ...
