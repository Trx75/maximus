"""The provider object the rest of the process holds when the engine can change under it.

ADR-019 classifies a field as live or restart-required, and the honest bound it states — "a
change lands on the next turn, never the one streaming" — is what this file exists to make true
for the inference engine. The runtime, the tool layer, the dream pipeline and the server were all
handed one provider object at startup; if a settings patch replaced that object, four consumers
would keep the client they were built with and the panel would report an engine the process is
not using. So they are handed *this* object instead, which satisfies the same protocol and
forwards to whichever provider is current.

The other half is the client the swap leaves behind. Closing it at the moment of the patch would
raise inside the turn that is streaming on it — the response is open, the text on screen is
mid-answer — so the old client is retired rather than closed, and released at the next housekeeping
tick once no turn is in flight. ``stop()`` closes both, so nothing is left open at shutdown.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

from .provider import LLMProvider
from .types import GenerationParams, HealthSnapshot, Message, ModelInfo, PerfSnapshot, StreamEvent
from .wire import safe_url

log = logging.getLogger("maximus.llm")

#: How many housekeeping ticks a retired client is offered ``close()`` after it starts failing.
#: Past that the handle stops trying and says so, because the alternative is a log line repeated
#: every few minutes for the rest of the process's life about a socket that will not let go —
#: and the third option, dropping it after one failure, was the bug the audit named (A-minor).
MAX_CLOSE_TRIES = 3


class ProviderHandle:
    """A stable ``LLMProvider`` that forwards to the provider chosen by settings."""

    def __init__(self, provider: LLMProvider) -> None:
        self._current = provider
        # Providers that were swapped out and not yet released. A list, not one slot, because a
        # person who changes the engine twice mid-answer leaves two clients behind and closing
        # only the newest one would leak the first.
        self._retired: list[LLMProvider] = []
        # Streams open on each provider this handle has pointed at. Counted here because this is
        # the one object every consumer's stream passes through: the turn runtime, the dream
        # pipeline and the skills distiller all ask this handle for one. The gate that decides
        # when a retired client may go asks the *turn runtime* whether a turn is in flight, and a
        # consolidation job is not a turn — so without a count of its own, a housekeeping tick
        # during an unattended job closes the client that job is still streaming on, and the job
        # dies mid-stage on a closed client.
        self._open_streams: dict[LLMProvider, int] = {}
        #: Close attempts spent on each retired client whose ``close()`` raised, keyed by identity
        #: (a provider is not necessarily hashable by value, and this must not keep one alive:
        #: the entry is popped the moment the client closes or is given up on).
        self._close_tries: dict[int, int] = {}

    # ------------------------------------------------------------------- swapping

    def adopt(self, provider: LLMProvider) -> bool:
        """Point at ``provider`` from here on. False when it is already the current one."""
        if provider is self._current:
            return False
        previous = self._current
        self._current = provider
        if previous is not None:
            self._retired.append(previous)
        log.info(
            "inference engine is now %s (%s); the turn in flight keeps the one it started on",
            getattr(provider, "engine_name", "unknown"),
            # The safe form, so that one rule — an endpoint is never named in full in this
            # package — holds everywhere rather than everywhere-except-the-startup-line.
            safe_url(getattr(provider, "base_url", "")) or "?",
        )
        return True

    @property
    def current(self) -> LLMProvider:
        return self._current

    @property
    def engine_name(self) -> str:
        """What the panel and the log call the engine that answers now."""
        return str(getattr(self._current, "engine_name", "unknown"))

    async def close_retired(self, *, force: bool = False) -> None:
        """Release the clients the swaps left behind. Safe to call on every housekeeping tick.

        ``force`` is for shutdown, where a client still being read is closed anyway: the streams
        are being cancelled with the process, and a client left open at exit is a socket left
        open. On a tick, a client with a stream on it goes back on the list for the next one.
        """
        if not self._retired:
            return
        pending, self._retired = self._retired, []
        still_read: list[LLMProvider] = []
        still_refusing: list[LLMProvider] = []
        for provider in pending:
            if not force and self._open_streams.get(provider):
                still_read.append(provider)
                continue
            try:
                await provider.close()
            except Exception as exc:  # pragma: no cover - closing must not break the loop
                # A close that failed is not a client that was released. It goes back on the list
                # for the next tick, like a client somebody is still reading: dropping it there
                # (which is what this used to do, one warning and no trace — the audit's A-minor
                # finding) left a connection this side no longer knew about, never retried. The
                # tries are bounded so a socket that never lets go cannot log the same failure
                # every tick for the rest of the process's life, and the give-up is said out loud
                # rather than stopped being said.
                tries = self._close_tries.pop(id(provider), 0) + 1
                log.warning(
                    "closing a retired %s client failed (try %d of %d): %s",
                    type(exc).__name__,
                    tries,
                    MAX_CLOSE_TRIES,
                    exc,
                )
                if force or tries >= MAX_CLOSE_TRIES:
                    log.warning(
                        "gave up on a retired %s client after %d close attempt(s): its connection "
                        "may stay open until this process ends",
                        type(provider).__name__,
                        tries,
                    )
                else:
                    self._close_tries[id(provider)] = tries
                    still_refusing.append(provider)
                continue
            self._close_tries.pop(id(provider), None)
        if still_read:
            log.info(
                "%d retired client(s) still have a stream open — trying again next tick",
                len(still_read),
            )
        if still_refusing:
            log.info(
                "%d retired client(s) refused to close — trying again next tick",
                len(still_refusing),
            )
        # Joined rather than assigned: ``await provider.close()`` above yields, and a swap in
        # that window has already appended to ``self._retired``.
        self._retired = still_read + still_refusing + self._retired

    async def close(self) -> None:
        await self.close_retired(force=True)
        await self._current.close()

    # ------------------------------------------------------------- protocol forwarding

    async def health(self) -> HealthSnapshot:
        return await self._current.health()

    async def metrics(self) -> PerfSnapshot:
        return await self._current.metrics()

    async def list_models(self) -> list[ModelInfo]:
        return await self._current.list_models()

    async def resolve_model(self) -> str:
        return await self._current.resolve_model()

    def stream(
        self, messages: list[Message], params: GenerationParams
    ) -> AsyncGenerator[StreamEvent]:
        # Not an ``async def``: the protocol's ``stream`` hands back an open generator, and a turn
        # that is mid-stream holds *this* one. Forwarding the call rather than re-implementing
        # the loop is what keeps cancellation working — closing the response aborts generation
        # server-side (ADR-005), and the turn owns the response the delegate opened.
        provider = self._current
        # Counted at the call, before anything is awaited. The window this closes is between "the
        # job asked for a stream" and "the job's first chunk arrived": a swap landing inside it
        # would otherwise retire the client the stream is about to open on.
        self._open_streams[provider] = self._open_streams.get(provider, 0) + 1
        return self._tracked(provider, provider.stream(messages, params))

    async def _tracked(
        self, provider: LLMProvider, events: AsyncIterator[StreamEvent]
    ) -> AsyncGenerator[StreamEvent]:
        """Forward one stream and give its count back when it ends, however it ends.

        The ``finally`` runs on a normal finish, on an exception out of the provider and on the
        cancellation the runtime uses to abort a turn, because all three close this generator. A
        generator handed out and never iterated would keep its count — every caller in this build
        iterates the iterator it is given, and the residue of that case is a retired client left
        open for one more tick than it needed, which is the smaller error here.
        """
        try:
            async for event in events:
                yield event
        finally:
            left = self._open_streams.get(provider, 0) - 1
            if left > 0:
                self._open_streams[provider] = left
            else:
                self._open_streams.pop(provider, None)

    async def complete(self, messages: list[Message], params: GenerationParams) -> str:
        return await self._current.complete(messages, params)

    def __getattr__(self, name: str) -> Any:
        """Anything a consumer asks for that this class does not declare.

        ``getattr(provider, "engine_name", None)`` and the optional-method idiom are used across
        this codebase (``pipeline.py`` reads ``apply_config`` the same way), and a wrapper that
        answered them with ``AttributeError`` would turn a capability the provider has into a
        capability the build does not have. Deliberately last: real attributes win.
        """
        return getattr(self._current, name)
