"""The stop that reaches the browser: what a cancelled turn does to the pages it left open.

Cancellation, as this process implements it, stops *this process*: the agent loop, the provider
stream, the tool call in flight. It has never reached a page. That gap was measured twice on
2026-11-02, both times by the same search, and the second measurement is the one that named the
shape — `data\browser` left **57** console logs spanning **69.2 s**, one new tab every **1.24 s**,
and **26** of those filenames timestamped *after* the turn was cancelled at 18:57:03.874 Z. The
thing running was
an init script the consent clicker attaches to the browser process (ADR-089), and a script inside a
page is not something a cancelled tool call can interrupt.

So the stop has to be a call *to the browser*, and it has to be one call. Closing tabs one at a
time loses a race against a page whose script is opening them: `browser_tabs action=close` closes
one tab per call, and the measured chain opened a new one every 1.24 s. `browser_close` ends the
browser, which ends every page and therefore every script running in one, and the server starts a
fresh browser on the next navigation. Nothing is lost that a server restart would have kept:
`[browser].isolated` is on by default, so the browser runs with `--isolated` and no profile is
written to disk (``browser/discovery.py``).

Two rules about who asks. The person pressed Stop; that is the only trigger, and it is not the
model's to reach for — this is not a tool the model is offered, and it bypasses the approval layer
because it *removes* capability rather than granting any: it closes pages, opens nothing and
navigates nowhere. And it only fires for a turn that actually used the browser, because a Stop
pressed over a turn that never opened a window must not close one that is sitting there from
something else.

What is *not* here: any claim about why a page misbehaved. The clicker's read of a consent badge is
a separate defect, still open and recorded as one (ADR-140). This module is the brake, not the
steering.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any, Protocol

from .discovery import BROWSER_SERVER

log = logging.getLogger("maximus.browser")

#: The remote tool that ends every page at once, named in the capture this build pins
#: (``fixtures/mcp-captures/playwright-0.0.83.json``). One name, because the choice between this and
#: closing tabs one by one is the whole design: a per-tab call races the chain it is meant to stop.
CLOSE_TOOL = "browser_close"

#: How long the stop is given before this module gives up on the answer. Deliberately far shorter
#: than ``[mcp].call_timeout_s`` (measured default 30 s, the clock a *model* call is given): a
#: person who pressed Stop should not wait half a minute to find out the browser would not answer,
#: and a browser that will not answer in two seconds is a browser being restarted anyway.
STOP_TIMEOUT_S = 2.0


class StopHub(Protocol):
    """The two hub methods this needs, and nothing else.

    A protocol rather than the hub class because the whole point of this module is that it can be
    run against a list of what was asked. ``McpHub`` satisfies it as it stands.
    """

    def is_connected(self, name: str) -> bool: ...

    async def call(
        self, server: str, remote_name: str, arguments: dict[str, Any]
    ) -> Any: ...


class BrowserStop:
    """One question — "close the browser this turn was driving" — and the answer as a sentence."""

    def __init__(
        self,
        hub: StopHub,
        *,
        server: str = BROWSER_SERVER,
        timeout_s: float = STOP_TIMEOUT_S,
    ) -> None:
        self._hub = hub
        self._server = server
        self._timeout_s = timeout_s

    @property
    def server(self) -> str:
        """The server this stops, which is the browser's, not a name this module invented."""
        return self._server

    async def __call__(self, servers: Sequence[str]) -> str:
        """Close the browser if the cancelled turn drove it. The answer is a sentence for the log.

        ``servers`` is what the cancelled turn called against, in the order it called them. Empty
        answer means "nothing here was mine to stop" — a turn that never touched the browser, or a
        build whose browser server is named something else. The caller does not print it; this
        module does, so the sentence cannot be dropped on the way.
        """
        if self._server not in servers:
            return ""
        if not self._hub.is_connected(self._server):
            said = (
                f"the {self._server} server is not connected, so there was no browser to "
                "close — nothing was asked of it"
            )
            log.info("browser stop: %s", said)
            return said

        try:
            result = await asyncio.wait_for(
                self._hub.call(self._server, CLOSE_TOOL, {}), timeout=self._timeout_s
            )
        except TimeoutError:
            said = (
                f"{CLOSE_TOOL} did not answer within {self._timeout_s:.0f} s. The browser may "
                "still be open; nothing was retried."
            )
            log.warning("browser stop: %s", said)
            return said
        except Exception as exc:  # pragma: no cover - McpHub answers with a result, not a raise
            said = f"{CLOSE_TOOL} raised {type(exc).__name__}: {exc}"
            log.warning("browser stop: %s", said)
            return said

        if getattr(result, "is_error", False):
            # The server's own words, capped: this goes into the log, and a server that answers a
            # close with a whole stack trace should not spend a line of it.
            problem = (getattr(result, "text", "") or "no text")[:200]
            said = f"{CLOSE_TOOL} reported a problem: {problem}"
            log.warning("browser stop: %s", said)
            return said
        said = f"{CLOSE_TOOL} closed the browser the cancelled turn was driving."
        log.info("browser stop: %s", said)
        return said
