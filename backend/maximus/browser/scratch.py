"""The browser server's working directory, and what happens to the files it fills it with.

A browser tool that is handed a ``filename`` writes its result there and answers with a link
instead of the content — ``addResult`` in ``playwright-core``'s ``coreBundle.js``. That is only a
deal the assistant can honour if it can then open the file. Until 2026-11-02 it could not, and the
two halves of that sentence are the two things this module owns:

* **Where the files go.** A relative ``filename`` is resolved by the server against its own
  workspace root, which is the directory it was started in (``workspaceFile``, ``options.cwd``).
  ``BrowserProbe.server_spec`` now sets that to this directory, so a scratch file is a scratch
  file and not a new untracked file in the source tree. It also narrows the server's own file
  guard, whose two allowed roots are this directory and the workspace.
* **How long they live.** They are scratch. They are gone when the conversation that made them
  ends, when that conversation is deleted, and when this process starts and finds what the last
  one left. A conversation reloaded from the history panel therefore shows links to files that
  are no longer there, which is the honest state of a scratch directory and not a bug to paper
  over: the transcript keeps the name, the bytes are gone.

The paths themselves are recorded in the store — one column on ``tool_calls``, migration 12 — and
not re-derived from ``args_summary``, because that field is a scrubbed, truncated rendering meant
for an approval card. A delete that unlinked files by parsing it would be guessing at paths.
"""

from __future__ import annotations

import logging
from pathlib import Path

from .consent import CONSENT_FILENAME

log = logging.getLogger("maximus.browser")

#: How much of a saved file is read back into the result the model sees. The whole file is not the
#: point: the model needs enough to act on, and ``[mcp].max_result_chars`` caps the result anyway
#: (default 12 000). Sized to sit beside that ceiling rather than replace it — a 4 000-character
#: excerpt plus the server's own link leaves room for the rest of a round's results, and the
#: sentence that follows the excerpt says how much was left out and where the rest is.
EXCERPT_CHARS = 4000

#: The byte window the excerpt reads — one bounded ``read``, not a whole-file slurp (ADR-179
#: audit: the cap used to be applied to bytes ALREADY in memory, so a saved multi-megabyte page or
#: download cost its full size in RAM to show four thousand characters). Read before decoding, so
#: a file that is not text is refused on the read rather than on a UnicodeDecodeError somewhere
#: past the cap. A screenshot is a real case: ``browser_take_screenshot`` takes a ``filename`` too,
#: and its bytes are not something to paste into a prompt. One extra byte past the window is read
#: only to answer "is there more"; a UTF-8 sequence the window cut in half is this window's own
#: artifact, not the file's — see ``excerpt``.
_READ_BYTES = EXCERPT_CHARS * 4


class BrowserScratch:
    """One directory the browser server writes into, and the rules for emptying it."""

    def __init__(self, root: Path) -> None:
        self._root = root

    @property
    def root(self) -> Path:
        return self._root

    def resolve(self, name: str) -> Path | None:
        """The file a ``filename`` argument names, if this directory owns it.

        ``None`` means "not ours to read or delete". The server resolves a relative name against
        this directory and refuses an absolute one outside it (``checkFile``), so anything it
        actually wrote is inside — and a path that is not inside is a name the model made up, or a
        directory that moved under us. Either way this build does not touch it.
        """
        if not name:
            return None
        try:
            resolved = (self._root / name).resolve()
        except OSError:
            return None
        if not resolved.is_relative_to(self._root.resolve()):
            return None
        return resolved

    def excerpt(self, path: Path, *, limit: int = EXCERPT_CHARS) -> str:
        """What the saved file holds, bounded — or the sentence saying it cannot be shown.

        This is the half that stops the loop. A model handed only ``- [Find results](page.txt)``
        has no way to read a file: the only file reader this build offers belongs to the desktop
        server, and that one is parked while a person is sitting at the machine (ADR-067) — which
        is exactly the headed case where the browser tools are in use. Reading the copy back here,
        inside this process, means the result is self-contained and no second call is needed.

        The read is bounded (ADR-179 audit), and the not-text verdict decodes with one concession:
        a byte window that ends inside a multi-byte sequence — two bytes for every ``é`` a French
        corpus carries daily — is the window's cut, not the file's, so a strict decode failing in
        the last three bytes (the longest UTF-8 sequence) of a window that has more bytes behind
        it retries past the partial character. Everything else stays strict, and a screenshot
        still answers the refusal: PNG's magic byte fails at offset 1, far from any boundary.
        """
        try:
            with path.open("rb") as handle:
                window = handle.read(_READ_BYTES + 1)
        except OSError as exc:
            return f"(the file at {path} could not be read: {exc})"
        if not window:
            return "(the file at that path is empty)"
        more = len(window) > _READ_BYTES
        chunk = window[:_READ_BYTES]
        try:
            text = chunk.decode("utf-8")
        except UnicodeDecodeError as exc:
            if not more or exc.start < len(chunk) - 3:
                return (
                    f"(the file at {path} is not text — its first {len(chunk):,} bytes do not "
                    "decode as UTF-8 — so its contents are not shown here; the link above is "
                    "the only way to it)"
                )
            text = chunk[: exc.start].decode("utf-8")
        shown = text[:limit]
        if len(shown) < len(text) or more:
            try:
                total = path.stat().st_size
            except OSError:
                total = len(chunk)
            return (
                f"{path.name} holds at least {total:,} bytes; the first {len(shown):,} "
                f"characters are below and the rest is in the file:\n{shown}"
            )
        return f"{path.name} holds {len(shown):,} characters:\n{shown}"

    # --------------------------------------------------------------------- removal

    def remove_files(self, paths: tuple[str, ...]) -> tuple[int, tuple[str, ...]]:
        """Unlink copies this directory holds. Returns (files removed, paths left behind).

        Same shape, and same two rules, as ``AttachmentStore.remove_files``: a path is honoured only
        if it sits under this root — the rows are written by this build, so a path outside it means
        the database was edited by something else, and deleting a file this module never wrote is
        not what a conversation delete is for — and a file that will not unlink is reported by path
        rather than swallowed.
        """
        root = self._root.resolve()
        removed = 0
        left: list[str] = []
        for raw in paths:
            path = Path(raw)
            try:
                resolved = path.resolve()
            except OSError:
                left.append(raw)
                continue
            if not resolved.is_relative_to(root) or resolved.name == CONSENT_FILENAME:
                continue
            if not resolved.is_file():
                continue
            try:
                resolved.unlink()
            except OSError:
                left.append(raw)
                continue
            removed += 1
        return removed, tuple(left)

    def sweep(self) -> tuple[int, tuple[str, ...]]:
        """Empty the directory, leaving the consent clicker where it is.

        Runs at startup, before any server is started. A scratch directory that survives the process
        that filled it is a directory nobody can account for — the conversations that made the files
        may be long deleted — and a person who looks in it has no way to tell what is safe to
        remove. ``consent.js`` is the one exception: it is not output, it is a file this build
        writes every launch and names on the server's command line (ADR-089), and deleting it would
        leave a flag pointing at nothing until the next write.
        """
        removed = 0
        left: list[str] = []
        try:
            entries = sorted(self._root.iterdir())
        except FileNotFoundError:
            return 0, ()
        except OSError as exc:
            return 0, (f"{self._root} could not be listed: {exc}",)
        for entry in entries:
            if entry.name == CONSENT_FILENAME or not entry.is_file():
                continue
            try:
                entry.unlink()
            except OSError:
                left.append(str(entry))
                continue
            removed += 1
        if removed:
            log.info("browser: cleared %d leftover file(s) from %s", removed, self._root)
        if left:
            log.warning(
                "browser: %d file(s) in %s would not unlink: %s",
                len(left),
                self._root,
                ", ".join(left[:5]),
            )
        return removed, tuple(left)
