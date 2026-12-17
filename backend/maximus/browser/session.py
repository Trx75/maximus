"""The live half of the browser capability: whether the next window will be visible.

The probe in ``discovery.py`` answers what this machine *has*, which does not change while the
process runs. What does change is ``[session].headed`` — the switch the status bar's chip
flips — and this object is what keeps the two honest to each other:

* ``wanted`` is what the settings layer says the person wants now;
* ``launched`` is what the running server's command line actually says, because that is the
  only answer to "will the next browser window be visible" that is not a wish.

When they differ, the difference is *reported* rather than papered over. A Playwright MCP
server decides headedness when it launches the browser, so changing the switch either causes a
relaunch (``mcp/lifecycle.py``) or leaves the running server as it is — and in that case the
surface says so instead of letting the chip imply a change that has not happened. That is the
same rule the settings layer applies to a restart-required field, applied to a capability rather
than to a number.

The relaunch is not this object's to perform: a tool-server session can only be entered and
exited by the task that owns it (``mcp/lifecycle.py``), and this is a synchronous settings
consumer. So it records what is wanted, and the server layer reports back what it started with.
"""

from __future__ import annotations

import logging
from dataclasses import replace

from ..config import AppConfig
from ..events import BrowserStatus
from ..server.bus import EventBus
from .discovery import BrowserProbe, BrowserRuntime

log = logging.getLogger("maximus.browser")


class BrowserSession:
    """What this process knows about the browser it can drive, and how visible it is."""

    def __init__(self, probe: BrowserProbe, *, bus: EventBus | None = None) -> None:
        self._probe = probe
        self._bus = bus
        #: The headedness the server was started with. Set by the entry point once the launch
        #: arguments are final, so it is a fact about a command line rather than a default.
        self._launched = probe.headed
        self._wanted = probe.headed
        #: Why the running server did not follow the switch, when that is the case. Empty means
        #: there is nothing to explain.
        self._note = ""

    @property
    def available(self) -> bool:
        return self._probe.available

    @property
    def probe(self) -> BrowserProbe:
        """What this machine turned out to have, as measured at startup."""
        return self._probe

    @property
    def wanted(self) -> bool:
        """What ``[session].headed`` asks for right now."""
        return self._wanted

    @property
    def launched(self) -> bool:
        """What the running server's command line says."""
        return self._launched

    @property
    def pending(self) -> bool:
        """The switch has moved and the running server has not followed it (yet)."""
        return self._wanted != self._launched

    def probe_for(self, headed: bool) -> BrowserProbe:
        """This machine, these paths, the other visibility flag.

        Nothing is re-resolved: a relaunch must use the runtime and the browser this build
        already measured, not a second opinion taken mid-session that could pick a different
        binary and call it the same capability.
        """
        return replace(self._probe, headed=headed)

    def adopt_runtime(self, runtime: BrowserRuntime) -> None:
        """Adopt the runtime the installed packages now describe, and repaint (ADR-088).

        The versions the panel shows are a measurement of files on disk, and an install has just
        changed those files. Leaving the startup measurement in place would have the browser row
        naming a version that is no longer there — the same dishonesty as a switch that did nothing,
        in the other direction. Nothing else moves: the entry point, the node binary and how they
        were found are still what this process measured, and the running server is on a command line
        built from them.
        """
        if self._probe.runtime == runtime:
            return
        self._probe = replace(self._probe, runtime=runtime)
        log.info("browser: the installed runtime now reads %s", runtime.describe())
        if self._bus is not None:
            self._bus.publish("browser.status", self.status(), replay=True)

    def mark_launched(self, *, headed: bool, note: str = "") -> None:
        """Record the headedness a server was actually started with, and repaint."""
        changed = headed != self._launched or note != self._note
        if headed != self._launched:
            log.info(
                "browser: the server is now running %s",
                "with visible windows" if headed else "headless",
            )
        self._launched = headed
        self._note = note
        if changed and self._bus is not None:
            self._bus.publish("browser.status", self.status(), replay=True)

    def mark_pending(self, reason: str) -> None:
        """Say why the running server did not follow the switch, instead of staying silent.

        "The switch moved and nothing happened" is only honest if the surface says so. The
        common case is a server the person defined themselves, which this build will not
        relaunch behind their back.
        """
        if reason == self._note:
            return
        log.warning("browser: %s", reason)
        self._note = reason
        if self._bus is not None:
            self._bus.publish("browser.status", self.status(), replay=True)

    def apply_config(self, config: AppConfig) -> None:
        """Adopt the live switch and repaint the control. Never re-resolves the machine.

        The browser paths, the isolation flag and the output directory are restart-required —
        they are baked into a command line that has already been built — so this reads exactly
        one field from the new configuration.
        """
        wanted = config.session.headed
        if wanted == self._wanted:
            return
        self._wanted = wanted
        log.info(
            "browser: %s",
            "windows should now be visible" if wanted else "windows should now be hidden",
        )
        if self._bus is not None:
            # Replayed like every other surface: a window that reconnects after the flip still
            # has to know whether what it is about to click will appear on the screen.
            self._bus.publish("browser.status", self.status(), replay=True)

    def status(self) -> BrowserStatus:
        """The surface as this process holds it, for ``hello`` and for ``browser.status``."""
        probe = self._probe
        problems = probe.problems
        if self._note:
            problems = (*problems, self._note)
        return BrowserStatus(
            available=probe.available,
            enabled=probe.enabled,
            headed=self._launched,
            wanted_headed=self._wanted,
            pending_restart=self.pending,
            browser=probe.browser.label if probe.browser else None,
            browser_path=probe.browser.executable if probe.browser else None,
            browser_source=probe.browser.source if probe.browser else None,
            runtime=probe.runtime.describe() if probe.runtime else None,
            isolated=probe.isolated,
            output_dir=probe.output_dir,
            problems=problems,
        )
