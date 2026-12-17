"""One door from the sidecar to the person's own native dialogs (ADR-172, ADR-191).

The webview cannot ask this question itself, and both halves of that sentence are
measured, not assumed: ``app\\src-tauri\\capabilities\\default.json`` grants the
webview zero permissions by written law, and a Chromium file input hands a folder
pick over as ``File`` objects with **relative** names only — an absolute path can
never come out of the page. 170 proved the shape for the other OS reach the panel
needs: the sidecar is the hand that touches the OS (``osopen.py``), so the dialog
that picks a folder lives here too.

Why Tk and no new dependency: the venv's own Python answers — measured
2026-11-11, this machine: Python 3.13.14, Tk 8.6, ``tkinter.filedialog`` importable
— so the interpreter the sidecar is built from carries the toolkit. The
``ImportError`` door sits at the module import, numpy-style (``service._map_work``'s
rule for the ``[rag]`` extra restated): a build packaged without Tk answers a
sentence instead of faulting. The import is written unconditionally inside the
``try`` at module scope so the dependency graph sees it — and ADR-195 measured the
limit of that argument: the spec's ``excludes`` line OUTVOTES the graph, and it
named tkinter from before this door existed, so every installed bundle from 172 to
195 shipped without Tk while every gate stayed green. The claim is no longer
carried by the import graph: it is carried by :func:`picker_self_test`, run as
``maximus-backend.exe picker --self-test`` by the packaging step and the portable
probe against the frozen executable itself.

Threading law: the caller reaches this through ``asyncio.to_thread``, and the Tk
root is created and used **on that same worker thread** — Tk's one-thread rule —
while the event loop keeps answering the socket. Nothing here runs a mainloop of
its own beyond what ``askdirectory`` drives for itself, and nothing here reads a
byte of the chosen directory: the dialog returns one string, and the write of an
intent stays the ``documents.add_source`` press it always was. ``mustexist=True``
is a kindness to the person at their own machine, not a guard — the existence
check that guards the corpus stays in ``add_source``.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("maximus.ospick")

try:  # the numpy-door shape: absence answers a sentence, not an unimportable module
    import tkinter
    from tkinter import filedialog
except ImportError:  # pragma: no cover - this venv has Tk; a wheel without it does not
    tkinter = None  # type: ignore[assignment]
    filedialog = None  # type: ignore[assignment]

#: Names the act in the dialog's own title bar, in the panel's own words: picking
#: here chooses nothing that gets written.
DIALOG_TITLE = "pick a folder to add to the corpus"


class PickerUnavailable(RuntimeError):
    """This build carries no folder dialog. A refusal sentence, raised where a
    trace would otherwise replace one."""


def tk_present() -> bool:
    """The cheap answer to "can this build open a native dialog" — the import door's
    state, and no root created. ``picker``'s status report is this and nothing else:
    a report that instantiated the toolkit it is only being asked about would be the
    side effect the documents report's own law forbids (ADR-195).
    """
    return tkinter is not None and filedialog is not None


def picker_self_test() -> dict[str, Any]:
    """The proof ``scripts/package.ps1`` and the portable probe run against the FROZEN
    sidecar (ADR-195, the person's fresh VM, 2026-11-16).

    An ``excludes`` line in the PyInstaller spec can outvote the import graph — that is
    exactly how every installed bundle since ADR-172 answered browse with this module's
    refusal sentence while the dev tree stayed green: the module imported cleanly on both,
    and only one of them could ever make a root. So "the module imports" is not the claim;
    the claim is that a root can be CREATED. ``tkinter.Tk()`` loads ``_tkinter``,
    ``tcl86t``/``tk86t`` and the Tcl/Tk script library, which is where a PyInstaller tree
    actually fails — the msvcp retarget's lesson (the 170-era scar: an import that is clean
    still dies at the first ``Tk()``). No dialog is opened and no window is left: the root
    is withdrawn the moment it exists and destroyed before this returns. Both dialog
    callables are read, because ``filedialog`` present without its two functions is the
    half-door nobody should meet for the first time at a panel press.
    """
    if not tk_present():
        return {
            "ok": False,
            "code": "tkinter:absent",
            "detail": "tkinter is not importable in this interpreter — this build was "
            "packaged without it",
        }
    try:
        root = tkinter.Tk()
    except Exception as exc:  # TclError/TkinitError and whatever a stripped tree answers
        return {"ok": False, "code": "tk:root", "detail": f"{type(exc).__name__}: {exc}"}
    try:
        root.withdraw()
        folder = callable(getattr(filedialog, "askdirectory", None))
        save = callable(getattr(filedialog, "asksaveasfilename", None))
    finally:
        root.destroy()
    ok = folder and save
    return {
        "ok": ok,
        "code": "ok" if ok else "filedialog:missing",
        "tkinter_version": tkinter.TkVersion,
        "tcl_version": tkinter.TclVersion,
        "folder_dialog": folder,
        "save_dialog": save,
    }


def pick_directory() -> str:
    """Open the native folder dialog and return the chosen path — ``""`` means the
    person closed it without choosing, which is an answer, not a failure.

    ``-topmost`` because the sidecar is a background process: a dialog that opened
    *behind* the app window would look like the press did nothing. The root is
    withdrawn the moment it exists — what the person sees is the dialog, never an
    empty Tk window beside it.
    """
    if tkinter is None or filedialog is None:
        raise PickerUnavailable(
            "this build has no folder dialog — tkinter is not in the packaged interpreter"
        )
    root = tkinter.Tk()
    try:
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except tkinter.TclError:
            # A desktop that refuses the attribute still gets a dialog; where it
            # lands in the z-order is that machine's, and inventing a fight over it
            # would fault a press that is otherwise answered.
            log.warning("the folder dialog could not claim the top of the z-order")
        chosen = filedialog.askdirectory(title=DIALOG_TITLE, mustexist=True)
    finally:
        root.destroy()
    return str(chosen or "")


#: Names the act in the save dialog's own title bar (ADR-191): the person is choosing a
#: name AND a place, and the dialog is the only writer on that chain.
SAVE_TITLE = "choose a name and place for the picture"

#: The extensions the save dialog offers, keyed by exactly the mimes this page paints —
#: ``answer_pictures.mime_of``'s answers and ``ResultPicture.tsx``'s ``PAINTABLE`` set
#: agreeing, which is also the set the save handler admits. An unknown mime never
#: reaches here: the handler refuses it before any dialog opens.
_SAVE_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/avif": "avif",
    "image/svg+xml": "svg",
}

#: Characters a Windows filename cannot hold, plus the separators a "suggestion" must
#: never smuggle: the frame may name a file, it may not name a place.
_FORBIDDEN_IN_NAME = set('<>:"/\\|?*')


def _safe_filename(name: str) -> str:
    """The save dialog's prefill, tamed before it is ever shown: last path segment only,
    unprintable and impossible characters removed, leading dots (which would hide the
    prefill) gone, capped short. This lives HERE rather than trusting the page — the
    "a suggestion can prefill a name and can never name a directory" claim of ADR-191
    is enforced at the dialog's own door.
    """
    tail = name.replace("\\", "/").rsplit("/", 1)[-1]
    tail = "".join(ch for ch in tail if ch.isprintable() and ch not in _FORBIDDEN_IN_NAME)
    return tail.strip().lstrip(".")[:100]


def save_picture(suggested: str, mime: str) -> str:
    """Open the native "save as" dialog and return the chosen path — ``""`` means the
    person closed it without choosing, which is an answer, not a failure (ADR-191).

    ``asksaveasfilename`` is the classic dialog the ask named — a place to browse and a
    name box, the control the person meets in Notepad — which is exactly what the
    webview's own download is not (a bar along the bottom of the window). ``initialfile``
    carries the page's suggestion through :func:`_safe_filename` first, and
    ``defaultextension`` gives a bare name the extension of the sniffed type. The
    threading law is ``pick_directory``'s word for word: this runs on an
    ``asyncio.to_thread``/``to_thread`` worker, the root is withdrawn the moment it
    exists, and ``-topmost`` because a dialog that opened *behind* the app window would
    look like the press did nothing.
    """
    if tkinter is None or filedialog is None:
        raise PickerUnavailable(
            "this build has no save dialog — tkinter is not in the packaged interpreter"
        )
    ext = _SAVE_EXTENSIONS.get((mime or "").lower(), "png")
    initial = _safe_filename(suggested)
    if initial and "." not in initial:
        initial = f"{initial}.{ext}"
    root = tkinter.Tk()
    try:
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except tkinter.TclError:
            # A desktop that refuses the attribute still gets a dialog; where it lands
            # in the z-order is that machine's.
            log.warning("the save dialog could not claim the top of the z-order")
        chosen = filedialog.asksaveasfilename(
            title=SAVE_TITLE,
            initialfile=initial,
            defaultextension=f".{ext}",
            filetypes=[(f"{ext.upper()} picture", f"*.{ext}"), ("any type", "*.*")],
        )
    finally:
        root.destroy()
    return str(chosen or "")
