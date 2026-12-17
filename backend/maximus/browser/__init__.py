"""The browser this assistant can drive, and the server that drives it (ADR-035).

``discovery.py`` answers three questions that cannot be assumed: which runtime can run a
Playwright MCP server on this machine, which browser that server should open, and what the
command line for it is. ``session.py`` owns the one live fact about it — whether the next
browser window will be visible.
"""

from .discovery import BrowserChoice, BrowserProbe, BrowserRuntime, probe_browser
from .session import BrowserSession

__all__ = [
    "BrowserChoice",
    "BrowserProbe",
    "BrowserRuntime",
    "BrowserSession",
    "probe_browser",
]
