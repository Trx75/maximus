"""Entry point for the frozen sidecar (``packaging/maximus-backend.spec``).

A separate file rather than ``-m maximus.__main__`` because the thing being frozen is a
command, not a module import, and PyInstaller's bootloader does not reproduce ``python -m``
semantics. It stayed three lines for a long time, on the theory that a build failure should
never be about this file; the one thing that belongs here now is a thing that can *only* be
here, so the theory has one named exception rather than a slow creep.

``freeze_support`` is that exception, and it is here rather than in ``maximus/__main__.py`` for
the reason this file exists at all: a ``spawn`` child of a **frozen** build re-executes
``sys.executable``, which is *this* executable, and the bootloader runs *this* file. Under
``sys.frozen``, ``multiprocessing.spawn.get_command_line()`` returns ``[sys.executable,
'--multiprocessing-fork', 'parent_pid=…', …]``, and without the call below the child falls
through into ``main()``, whose parser reads the child's ``parent_pid=14740`` as its ``command``
positional and exits 2. Measured on 2026-11-09, twice: the packaging take's frozen ``documents
--self-test`` reported ADR-161's guarded extractor as "the extractor process died before
answering (exit code 2)", with ``maximus: error: argument command: invalid choice:
'parent_pid=14740'`` on stderr, and the same failure reproduced against a ten-line PyInstaller
build. Unfrozen, the child is launched as ``python -c "from multiprocessing.spawn import
spawn_main; …"``, which never reaches a parser — which is why the dev tree, and the whole pytest
suite, never saw it. PyInstaller's own ``pyi_rth_multiprocessing`` hook replaces ``freeze_support``
with the version that runs ``spawn_main`` on this argv shape, but the hook is reached only
*through* the call: a bundle needs it and a venv never notices it is missing. In a parent the call
returns immediately — the detection is on ``sys.argv`` — and it reads the start method with
``allow_none=True``, so it cannot lock in a default that ``rag/extract.py``'s explicit
``get_context("spawn")`` would later have to live with.
"""

from __future__ import annotations

import multiprocessing

from maximus.__main__ import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
