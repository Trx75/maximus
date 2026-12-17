"""One door from a path to the operating system's own file association (ADR-170).

Two doors in this build reach for the same OS act, and until now each carried its own copy:
:func:`helppages.open_in_browser` handing the help index (and the licence report) to whatever
this machine chose for HTML, and ``rag.service.open_file`` handing one indexed corpus file to
whatever this machine chose for *its* extension. The act is identical — ShellExecute via
``os.startfile``, the association is the machine's, never a program table of ours — so it
lives here once: two copies of an OS hand-off are one drift apart in exactly the way the
roster law of 166/169 warns about.

The honesty rule is inherited verbatim from the help door and belongs to the shape of the
call itself: the first word returned says the request LEFT THIS PROCESS and was ACCEPTED,
never that a window appeared — no local call observes the second, and a button claiming it
would be reporting something it did not measure.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

log = logging.getLogger("maximus.osopen")


def hand_to_os(target: Path, *, what: str) -> tuple[bool, str]:
    """``(handed_over, detail)`` — the association the person's own machine owns decides
    which program answers, which *is* the extension-to-application binding, with no table of
    ours second-guessing it.

    ``what`` feeds only the log line ("the help", a file path): the sentence has to name
    what went wrong without inventing which door it happened at.

    Whether this particular file *may* be opened stays the CALLER's decision — ``helppages``
    keeps its own ``is_file`` sentence about its own index page, ``open_file`` keeps the
    corpus-law sentence about a row whose file left disk — this function decides only *how*
    the hand-off happens. ``webbrowser`` exists for a non-Windows build that does not ship;
    it was carried over from the help door rather than invented, so the shared copy behaves
    exactly like the copy it replaces. On Windows, ``os.startfile`` is ShellExecute over the
    resolved path — an association lookup, never a shell string, so there is no command
    line for anything to be smuggled into.
    """
    resolved = target.resolve()
    try:
        if sys.platform == "win32":
            os.startfile(os.fspath(resolved))
            return True, str(resolved)
        import webbrowser

        return webbrowser.open(resolved.as_uri()), str(resolved)
    except OSError as exc:
        log.warning("%s could not be handed to the operating system: %s", what, exc)
        return False, f"the operating system refused to open it: {exc}"
