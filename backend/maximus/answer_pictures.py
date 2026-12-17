r"""A picture the answer points at, read from the workspace and sent to the window.

The model writes files. A chart it drew with a shell command lands in the working directory, and the
answer then says so in the one markup form a chat model knows:

    ![Graphique des prix du Nutella](file:///D:/…/data/workspace/nutella_prix.png)

Nothing in this app can follow that reference. The page is granted no file APIs and its CSP loads
media from itself only (``img-src 'self' data:``), so the renderer in ``app/src/lib/markdown.tsx``
prints the alt text as a chip and says, in its tooltip, that no image was loaded. Measured
2026-10-28 on the conversation that prompted this module: the reply's own text named the path, the
window drew the chip, and ``document.querySelectorAll(".transcript img").length`` was 0.

So the reference is followed **here**, where a path is a thing this process can check, and what
travels to the window is the bytes and no location — the same shape ``ToolImage`` already carries
for a picture a tool returned (ADR-070). The rule that keeps the two halves honest is the one
``store/attachments.py`` states for the other direction: **the side that knows the disk decides the
path, and the wire carries no path.** A reference in model text is not a request this process obeys;
it is a claim about a file, and it is checked before a single byte is read.

Three checks, in this order, because each is cheaper than the next and each is the one that matters
when the earlier ones pass:

* **Inside the workspace.** The candidate is resolved (which follows symlinks and normalises drive
  letters and 8.3 names on Windows) and then required to sit under the working directory — the same
  directory ``shell_run`` starts in, which is the only place this app puts files the model chose the
  name of. A reference to ``C:\Users\user\.ssh\id_rsa`` is refused, and so is a symlink inside the
  workspace that points at it: resolving first and containing second is what makes the second check
  mean anything.
* **A picture type this page paints.** The type is read from the bytes, not from the suffix — a file
  called ``chart.png`` whose first bytes are ``<script`` is not a PNG. The set is the one
  ``ResultPicture.tsx`` will put in an ``<img>``; anything else is a sentence.
* **Small enough for one frame.** The ceilings are the tool-picture ceilings, deliberately the same
  numbers: ``__main__.py`` derives the socket's frame ceiling from them, so a second, larger budget
  for answer pictures would be a frame the transport refuses — a refusal that arrives as a dropped
  connection rather than as a sentence.
  ``tests/test_answer_pictures.py::test_the_ceilings_are_the_tool_picture_ceilings`` pins the
  agreement instead of trusting the comment.

A refusal is a sentence the person reads, naming the file and why. Silence here would read as "there
was no picture", which is the wrong answer in every case below — including the common one, where the
model wrote a path for a file it never created.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import unquote, urlsplit

from .events import ToolImage

#: Per picture, per answer, and per answer in total. The same numbers as ``mcp/client.py``'s
#: ``MAX_RESULT_IMAGE_*``, for the reason in this module's docstring: one frame ceiling for the
#: whole wire, derived from these three by ``__main__.py``. Pinned by
#: ``test_pictures.py::test_the_ceilings_match_the_tool_picture_ceilings``.
MAX_ANSWER_IMAGE_BYTES = 2 * 1024 * 1024
MAX_ANSWER_IMAGES = 4
MAX_ANSWER_IMAGE_TOTAL_BYTES = 4 * 1024 * 1024

#: How many refusal sentences one answer may carry. Every one of them embeds a name the model
#: wrote, and an answer is allowed to be 32 000 characters of it, so an unbounded list is a frame
#: whose size the model chooses — and `events.py` declares the field with ``max_length=16``, so an
#: unbounded producer would be a payload the wire contract refuses. The count is stated in the
#: sentence that replaces the rest, because "there were more and they are not listed" is a fact the
#: person can act on and silence is not.
MAX_ANSWER_PROBLEMS: Final = 16

#: The markdown image form, in the same shape the window's own renderer matches: an inline span
#: whose text is the alt of an ``![alt](target)`` in the same answer is the form this has to read.
#: The two agreeing is what the window probe measures end to end — ``scripts/webview-probe.mjs``'s
#: "a picture the answer's own words point at" section requires a ``.refused-media`` chip *and* a
#: painted ``img`` in the same box, which is exactly the pair that breaks if one side sees a
#: reference the other does not. No unit test compares the two patterns: the renderer has no
#: exported pattern to compare against, and the probe is the check that exists.
_IMAGE_REFERENCE: Final = re.compile(r"!\[[^\]]*\]\(\s*(?P<target>[^)\s]+)(?:\s+\"[^\"]*\")?\s*\)")

#: A ``file:`` URL's path on Windows, where the drive letter may arrive after a leading slash
#: (``file:///D:/x/y.png``) or, written by hand, without one (``file://D:/x/y.png``).
_WINDOWS_DRIVE: Final = re.compile(r"^/[A-Za-z]:")

#: The same drive letter when the parser puts it in the *authority* instead of the path, which is
#: what ``file://D:/x/y.png`` parses to (``netloc='D:'``). It is a drive, not a host.
_NETLOC_DRIVE: Final = re.compile(r"^[A-Za-z]:$")

#: A bare Windows path. It has to be recognised before the scheme is read, because ``urlsplit``
#: calls the drive letter a scheme: ``D:\charts\a.png`` arrives as scheme ``d``, and answering
#: "unknown kind of reference (d:)" to a path this process can open would be a refusal invented by
#: the parser. Measured on the Python 3.13 this build runs.
_WINDOWS_PATH: Final = re.compile(r"^[A-Za-z]:[\\/]")

#: A name is printed in a sentence the person reads, and a file name may hold a control character.
#: The ones that would move the sentence are dropped rather than escaped.
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f]")

#: Picture types this page will put in an ``<img>``, and the bytes that say so. Kept in step with
#: ``PAINTABLE`` in ``ResultPicture.tsx`` by the same test that pins the ceilings.
_MAGIC: Final[tuple[tuple[bytes, int, str], ...]] = (
    (b"\x89PNG\r\n\x1a\n", 8, "image/png"),
    (b"\xff\xd8\xff", 3, "image/jpeg"),
    (b"GIF87a", 6, "image/gif"),
    (b"GIF89a", 6, "image/gif"),
)


@dataclass(frozen=True)
class AnswerPictures:
    """What one answer's references turned out to be.

    ``images`` is what the window paints; ``problems`` is what it says about the rest. The two are
    never a trade — a reference that became a picture contributes to neither list twice, and a
    reference that did not always contributes a sentence.
    """

    images: tuple[ToolImage, ...] = ()
    problems: tuple[str, ...] = ()


def _human_size(bytes_: int) -> str:
    """A size in the units a person reads, the same way the window writes them."""
    if bytes_ < 1024:
        return f"{bytes_} B"
    if bytes_ < 1024 * 1024:
        return f"{round(bytes_ / 1024)} KB"
    return f"{bytes_ / (1024 * 1024):.1f} MB"


def _target_to_candidate(target: str) -> tuple[str, str]:
    """Turn a reference's target into a path, or into the reason it has none.

    ``(path, problem)``, and exactly one of the two is non-empty — which is what lets the caller ask
    one question (`if problem`) instead of two.
    """
    if _WINDOWS_PATH.match(target):
        return target, ""
    try:
        split = urlsplit(target)
    except ValueError:
        # The parser raises on a malformed authority — `file://[` and `http://[` both answer
        # "Invalid IPv6 URL", measured on 3.13 — and this target is model-authored text, so a
        # stray bracket is a thing that happens. It is not a small thing either: the raise
        # travels out of this module into `_end`, which has already marked the turn ended by
        # then, so the terminal frame is never published and the retry path records the
        # assistant's row a second time.
        return (
            "",
            "the answer's reference is not something this app can read, so nothing was opened",
        )
    scheme = split.scheme.lower()
    if scheme in {"http", "https", "ftp", "ws", "wss"}:
        # Named rather than refused in silence: the model is often pointing at a chart someone else
        # drew, and "the app loads no pictures from the network" is a fact about the app that the
        # person, unlike the model, can act on.
        return "", "the answer points at a picture on the network, which this app does not load"
    if scheme == "data":
        return "", "the answer carries a picture inside the text, which this app does not read"
    if scheme and scheme != "file":
        return "", (
            f"the answer points at an unknown kind of reference ({scheme}:), which is not a file"
        )
    if scheme == "file":
        if split.netloc and split.netloc.lower() not in {"", "localhost"}:
            if _NETLOC_DRIVE.match(split.netloc):
                # A drive letter read back as an authority is not another machine.
                # `file://D:/x/a.png` is how a Windows model writes a local path when it writes one
                # as a URL, and the parser hands back `netloc='D:'` — measured. Refusing that form
                # was measured too: the answer got "another machine's files" for a file on this one,
                # and the drive branch below it was unreachable for the spelling this module's own
                # docstring promises.
                return unquote(f"{split.netloc}{split.path}"), ""
            # A `file:` URL naming another machine is not a local file, and reaching for it would
            # be this process opening a network share on the strength of model text.
            return "", "the answer points at another machine's files, which this app does not open"
        path = unquote(split.path)
        if _WINDOWS_DRIVE.match(path):
            path = path[1:]
        # `file:///` and `file://C:/` name a root and no file. Left alone they would reach the
        # "is it a file" check and be reported as a missing file with no name to show.
        if not path.rstrip("/"):
            return "", "the answer points at no file at all"
        return path, ""
    # No scheme at all. A relative `chart.png` is the ordinary case, and a bare `D:\charts\a.png`
    # was taken above before the parser could call the drive letter a scheme. Backslashes are left
    # alone, because on Windows they *are* the separator and `Path` reads them.
    return target, ""


def mime_of(head: bytes) -> str:
    """The picture type the bytes claim, or ``""`` when they claim none this page paints.

    Public because ``store/attachments.py`` asks the same question from the other side of the
    transaction (ADR-152): before an attached file's copy is shown to the model as a picture, its
    *bytes* — not the suffix a browser reported — have to say what they are. One sniff for both
    directions is the only way the two can never disagree about what a picture is.
    """
    for magic, length, mime in _MAGIC:
        if head[:length] == magic:
            return mime
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[4:8] == b"ftyp" and head[8:12] in {b"avif", b"avis"}:
        return "image/avif"
    # An SVG is markup, and markup is only a picture to this page when it starts as one. A file that
    # begins with `<svg` cannot also be a document a browser would run: the sandbox around an SVG
    # reached through `<img>` is what makes that safe, and it is the same argument
    # ``ResultPicture.tsx`` records for the pictures a tool returned.
    stripped = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    if stripped[:4] in {b"<svg", b"<?xm"}:
        return "image/svg+xml"
    return ""


def _name_of(target: str) -> str:
    """The file's own name, for the sentence about it. Never the directory it sits in."""
    tail = target.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    cleaned = _CONTROL.sub("", tail)
    return cleaned or "(unnamed)"


def answer_pictures(text: str, root: Path | None) -> AnswerPictures:
    """The pictures one answer's references point at, read from inside ``root``.

    ``root`` is the working directory the shell starts in — ``[shell].cwd``, or
    ``<data dir>/workspace`` when that is empty. ``None`` means this build has no such directory,
    and the answer is then the empty one with no sentence: nothing was refused, because nothing was
    looked at.
    """
    if not text or root is None:
        return AnswerPictures()
    references = _IMAGE_REFERENCE.findall(text)
    if not references:
        return AnswerPictures()
    # Resolved once, and resolved *before* anything is compared to it: containment is only a fact
    # about the resolved form, since that is the form with the symlinks followed and the drive
    # letter and separators normalised. `resolve(strict=False)` does not raise for a directory that
    # is simply missing — those references fail the "is it there" check below, which is the truth.
    base = root.resolve()

    images: list[ToolImage] = []
    problems: list[str] = []
    total = 0
    for raw in references:
        target, refusal = _target_to_candidate(raw)
        if refusal:
            problems.append(refusal)
            continue
        name = _name_of(target)
        candidate = Path(target)
        if not candidate.is_absolute():
            candidate = base / candidate
        try:
            resolved = candidate.resolve()
        except (OSError, ValueError):
            # `ValueError` is not hypothetical: a percent-encoded NUL in a `file:` URL survives
            # `unquote`, and `Path` refuses an embedded null. The name is quoted and the exception
            # is not, because the exception's text is the path.
            problems.append(f"`{name}` is a path this app cannot look at")
            continue
        if resolved != base and base not in resolved.parents:
            # The name is quoted and the directory is not, so the person can find the file the
            # answer meant without this window printing where the answer put it.
            problems.append(f"`{name}` is outside the working directory, so it is not shown")
            continue
        try:
            if not resolved.is_file():
                # Covers the file that was never written — the common case, and the one where a
                # silent chip is worst, because it is the model's claim about its own work that
                # did not come true. Also covers the answer that pointed at the directory.
                problems.append(f"the answer points at `{name}`, which is not there")
                continue
            size = resolved.stat().st_size
        except (OSError, ValueError):
            problems.append(f"the answer points at `{name}`, which is not there")
            continue
        if size > MAX_ANSWER_IMAGE_BYTES:
            problems.append(
                f"`{name}` is {_human_size(size)}, over the "
                f"{_human_size(MAX_ANSWER_IMAGE_BYTES)} one picture may be"
            )
            continue
        if total + size > MAX_ANSWER_IMAGE_TOTAL_BYTES:
            problems.append(
                f"`{name}` is not shown: the pictures in this answer together pass "
                f"{_human_size(MAX_ANSWER_IMAGE_TOTAL_BYTES)}"
            )
            continue
        if len(images) >= MAX_ANSWER_IMAGES:
            problems.append(
                f"`{name}` is not shown: an answer may carry "
                f"{MAX_ANSWER_IMAGES} pictures and this one points at more"
            )
            continue
        try:
            data = resolved.read_bytes()
        except (OSError, ValueError) as exc:
            # The type and not the message: an OSError's message is the path.
            problems.append(f"`{name}` could not be read ({type(exc).__name__})")
            continue
        # Checked again against what was actually read. The file may have been replaced between the
        # `stat` and the read, and a picture past the ceiling would fail *validation* of the frame
        # rather than this sentence — which is a crash in the middle of a transcript instead of a
        # line the person can read.
        if len(data) > MAX_ANSWER_IMAGE_BYTES:
            problems.append(
                f"`{name}` grew past {_human_size(MAX_ANSWER_IMAGE_BYTES)} while it was being read"
            )
            continue
        # The total is accounted from the bytes, not from the `stat` above. The per-picture ceiling
        # is re-checked after the read for exactly this reason and the total was not, so a file that
        # grew between the two — staying under the one-picture ceiling — could push the frame past
        # the total it is budgeted against, and the frame is what the socket's own maximum size is
        # derived from. That is a dropped connection where the person should have got a sentence.
        if total + len(data) > MAX_ANSWER_IMAGE_TOTAL_BYTES:
            problems.append(
                f"`{name}` is not shown: the pictures in this answer together pass "
                f"{_human_size(MAX_ANSWER_IMAGE_TOTAL_BYTES)}"
            )
            continue
        mime = mime_of(data[:32])
        if not mime:
            problems.append(f"`{name}` is not a picture this app paints")
            continue
        total += len(data)
        images.append(
            ToolImage(
                mime=mime,
                data=base64.b64encode(data).decode("ascii"),
                size_bytes=len(data),
            )
        )
    # One slot fewer than the field allows, because a row whose pictures were dropped for the
    # frame's own budget gets `frame_budget_problem()` appended to this list on its way to the wire
    # (`store/conversations.py`), and a list that reaches the declared maximum from that addition is
    # a payload the contract refuses rather than a transcript with one sentence too many.
    if len(problems) > MAX_ANSWER_PROBLEMS - 1:
        left = len(problems) - (MAX_ANSWER_PROBLEMS - 1)
        problems = [
            *problems[: MAX_ANSWER_PROBLEMS - 1],
            f"{left} more reference(s) in this answer are not described one by one",
        ]
    return AnswerPictures(images=tuple(images), problems=tuple(problems))


def frame_budget_problem() -> str:
    """The sentence for the pictures one frame could not carry.

    Written here because the number in it is this module's. A caller that paraphrased the ceiling
    would be free to be wrong about it, and a person counting pictures on screen is going to compare
    this sentence with a number.
    """
    return (
        "the pictures in this answer are not shown: the pictures in this conversation together "
        f"pass {_human_size(MAX_ANSWER_IMAGE_TOTAL_BYTES)}, which is the most one frame carries"
    )


def workspace_root(configured_cwd: str, data_dir: Path) -> Path:
    """The directory an answer's picture references are read from.

    This is the shell's working directory, and the three branches here mirror
    ``shell/service.py:_resolve_cwd`` rather than paraphrasing it: a configured ``[shell].cwd`` that
    is a directory, that same setting's fallback to the data directory when it is not, and
    ``<data dir>/workspace`` when nothing is configured. The mirror matters because the model is
    told one directory and this process reads another if the two rules disagree — a chart the model
    wrote where it was told to write it, reported as missing. ``test_answer_pictures.py`` pins the
    mirror against the service's own answer.

    Unlike the service, this never creates the directory: a picture reference is not a reason to
    leave a directory behind on a machine where the shell capability is switched off.
    """
    if configured_cwd:
        return Path(configured_cwd) if Path(configured_cwd).is_dir() else data_dir
    return data_dir / "workspace"


def answer_pictures_hook(
    root: Path | None,
) -> Callable[[str], AnswerPictures]:
    """The callable the runtime and the store are wired with.

    A hook rather than a call into this module from both places, for the reason every other runtime
    dependency has (``context_provider``, ``skills_provider``, ``attachment_lookup``): the caller
    stays ignorant of the disk, and a test hands in a function instead of a filesystem.
    """
    return lambda text: answer_pictures(text, root)
