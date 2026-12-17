"""Document text out of the files a person pointed the indexer at (ADR-161).

The corpus this person has is not mostly documents — their Desktop was walked on 2026-11-08 and
found 1 258 files / 35.8 GB (1 264 files by the scan that closed the benchmark, the tree being
live), of which 29 GB is video — and an extension allow-list is what stands between the
indexer and a machine's junk drawer. So this module is small and picky: it turns the ten text-
bearing formats the milestone named into a string, and it refuses everything else with a sentence
that names the extension.

**No extraction library.** OOXML (`.docx/.xlsx/.pptx`) and ODF (`.odt/.ods/.odp`) are ZIP archives
of XML, and what this tier needs is *text*, not a document object model — so it is the stdlib
`zipfile` reading selected members plus `ElementTree` picking the text nodes, the same never-
extract-read-members-through-the-ZIP-API discipline ADR-156/159 established for untrusted
archives. The only dependency is **pypdf** for PDF, because every stdlib route to PDF text is
worse than refusing the format; heavyweight libraries (python-docx, openpyxl, BeautifulSoup) are
rejected against the standing rule, and each refusal here is a narrower question than the library
would answer.

**Reading is the whole contract.** The person's correction binds this file and every caller:
*"don't delete my stuff"*. Nothing in this module opens a file for anything but reading, and the
one refusal a real corpus hits — the size ceiling — happens on `stat` before a byte is opened.
An unreadable, encrypted or malformed file comes back as an ``ExtractionError`` **sentence naming
the file**, because the index reports per-file failures to a panel and a traceback has no place
in a row — and so does a file that parses cleanly but says nothing, which the real corpus turned
out to contain (scanned image pages; this build does not OCR) — 42 of their 192 corpus files, as
it turned out. And one file in the real corpus answered *no exception at all* — five-plus minutes
inside pypdf on a 27 MB PDF — which is why anything that walks a directory nobody curated calls
:func:`extract_text_guarded` instead: the same sentences, enforced in a killable child process,
because "one bad file never ends the run" is only real if the run can outlive a file that never
ends. That proof is no longer hypothetical: the benchmark run put all 192 of their files through
the guard, and that same PDF answered with a refusal sentence at 120.11 s while the run went on
and read the other 191.
"""

from __future__ import annotations

import logging
import multiprocessing
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from multiprocessing.connection import Connection
from pathlib import Path
from typing import cast

# No pypdf import at module scope (the deferral ADR-162 asked for, and the reason is measured):
# importing pypdf costs **240.7 ms** on this machine, and the processes that should pay it are the
# ones that parse. A parent that stands a documents layer up for ``serve`` parses nothing itself —
# every real file goes through :func:`extract_text_guarded`'s spawn child, which imports this
# module fresh and reaches ``_pdf_text`` for exactly the PDFs. The import sits where the parse is.
# Formats v1 indexes. The keys are lowered suffixes; everything else is refused by name, which is
# what makes the **192-document** corpus out of the person's 1 264-file Desktop (2026-11-08 walk,
# stat only) without opening the other 1 072 files' bytes at all — 29 GB of video among them.
# Legacy binary Office (``.doc/.xls/.ppt``, OLE streams) is not
# on the list and is *said so* rather than silently dropped — the modern OOXML path is the built
# one, and pretending otherwise would be the silent gap this tree refuses.
SUPPORTED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".txt",
        ".md",
        ".html",
        ".htm",
        ".docx",
        ".xlsx",
        ".pptx",
        ".odt",
        ".ods",
        ".odp",
        ".pdf",
    }
)

#: The walk refuses a larger file **before opening it**. Measured against the real corpus this
#: exists to protect (their largest text-bearing file is a 37 MB .docx that is mostly embedded
#: images), and it bounds what one pathological member of one archive can make the indexer read.
MAX_FILE_BYTES = 100 * 1024 * 1024

#: A single ZIP member this build will read. A 37 MB .docx keeps this untripped (its `document.xml`
#: is kilobytes; the weight is in `word/media/`); the ceiling is for the zip-bomb shape — a two-
#: kilobyte member that unzips to a gigabyte of XML.
MAX_ZIP_MEMBER_BYTES = 32 * 1024 * 1024

#: Extracted text beyond this is cut, with ``truncated`` set and the index reporting the cut rather
#: than quietly embedding less than the file said. Measured against the real corpus (143 documents
#: that answered, 3.7 M characters between them): the largest single yield was **318 102
#: characters** from one PDF, the median PDF 2 791, and ``truncated`` fired on **zero** files — so
#: this ceiling is ~6x the biggest thing this person's files produced, and it exists for the file
#: nobody has written yet rather than for anything in their tree.
MAX_TEXT_CHARS = 2_000_000

#: How long one file's extraction may take before the guard kills it. Decided by measurement,
#: not taste: on this person's own Desktop, one real 27 392 034-byte PDF (``HS2/ISO-27005/
#: ISO27005_2022_en-Laurent_THOMAS.pdf``) still had not finished extracting after **300 seconds**
#: — faulthandler dumps every 20 s through the whole window named pypdf's content-stream parser
#: (``_parse_content_stream`` → ``read_object`` → ``PdfObject.__new__``) — while every other PDF
#: in the same walk took at most seconds. In-process there is no way to win that argument: pure
#: Python loops cannot be interrupted from outside, and a process this parser takes down outright
#: takes the backend with it. The wall is the process boundary.
#:
#: The benchmark then closed the argument on both sides of that file (2026-11-08, 192 candidates,
#: one guarded child each): the English 27 MB PDF became a refusal row at **120.11 s** (kill and
#: reap inside the same tenth of a second, the run walking on to the next file), and the margin
#: over health is pinned by the slowest file that *did* answer — its own French sibling
#: ``ISO27005_2022_fr-Laurent_THOMAS.pdf``, **57.22 s**, two-and-a-bit times under the wall. Below
#: them the distribution is flat: median **1.61 s** over all 192 files, floor **1.15 s** (which is
#: the spawn itself — a two-character ``.txt`` costs the same 1.15 s as nothing at all). So 120 s
#: is not a tight guess and not a loose one: it is ~2x the worst healthy file on this corpus, and
#: the only file on it that ever came close is the one that never answers.
DEFAULT_EXTRACT_TIMEOUT_S = 120.0


class _FontWarningSink(logging.Handler):
    """Keeps pypdf's "install fontTools to fully parse this CFF Type1 font" warnings off stderr."""

    def __init__(self, sink: list[str] | None) -> None:
        super().__init__()
        self._sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if "fontTools" in message and self._sink is not None:
            self._sink.append(message)


def quiet_pypdf_font_warnings(sink: list[str] | None = None) -> None:
    """Say pypdf's per-font warnings once by being silent about them, or count them if given a list.

    The person's real PDFs produce hundreds of these (their files name embedded Frutiger/
    Akzidenz/Le-Monde-Journal fonts; text extraction still works without fontTools) — hundreds of
    stderr lines in a run whose real finding is one line is how findings get buried, which is
    literally what happened to the first two takes of the benchmark. Callers who want the count
    pass a list; the guarded child calls this with ``None`` so its parse noise dies with it.
    """
    log = logging.getLogger("pypdf")
    log.addHandler(_FontWarningSink(sink))
    log.propagate = False


def _guarded_child(conn: Connection, path_str: str) -> None:
    """The child's whole job: extract, and hand back one tagged outcome in one frame.

    Module-level because Windows ``spawn`` finds the target by import, and it imports
    ``maximus.rag.extract`` fresh in the child — nothing here shares state with the parent, which
    is also what makes the isolation worth paying for. One ``send`` is the entire protocol: the
    pipe's read end reports EOF the moment this process ends, cleanly or killed, which is how the
    parent tells an answer from a death from silence.
    """
    quiet_pypdf_font_warnings()
    try:
        conn.send(("ok", extract_text(Path(path_str))))
    except ExtractionError as exc:
        conn.send(("refused", str(exc)))
    except Exception as exc:  # a parser crash in here is still one sentence for the row
        conn.send(("crashed", f"{type(exc).__name__}: {exc}"))


def extract_text_guarded(
    path: Path, *, timeout_s: float = DEFAULT_EXTRACT_TIMEOUT_S
) -> Extracted:
    """One file's extraction in a disposable child process, waited on for at most ``timeout_s``.

    Same sentences as ``extract_text`` — the refusal travels back through the pipe as a string —
    plus the two the in-process version could not honestly promise: a file that will not stop
    parsing gets *killed*, and its row says so; a file that takes the parser down with it comes
    back as a sentence naming the exit code instead of taking the indexing job (or the backend)
    down too. Measured cost on this machine: 1.39 s per file end to end (spawn + imports +
    extraction of a median-size real txt, three runs identical — ``scratch/spawn-cost.py``), and
    the digest rule means that cost is paid once per file generation, not per run.
    """
    spawn = multiprocessing.get_context("spawn")
    reader, writer = spawn.Pipe()
    child = spawn.Process(target=_guarded_child, args=(writer, str(path)), daemon=True)
    child.start()
    # Our copy of the child's end goes away first: from here, the child dying (finished, crashed
    # or killed) is the only way the answer pipe can end, so poll()/recv() below answer all three
    # questions — answered, died, or never will — without a thread of our own parked on the wait.
    writer.close()
    answered = reader.poll(timeout_s)
    early = child.exitcode  # None still means running; a number means it died on its own
    outcome: object = None
    if answered:
        try:
            outcome = reader.recv()
        except EOFError:  # died between the first byte and the last: a partial frame is no answer
            outcome = None
    reader.close()
    # Every path reaps the child before this function returns — answer, partial answer or no
    # answer. A child that finished sending but stalls on its own exit, or one that outlived the
    # wall, is killed here rather than left to accumulate next to the walk (take 12 of the
    # benchmark showed exactly such a live child behind a parent that had moved on).
    if child.exitcode is None:
        child.kill()
    child.join()
    if outcome is None:
        if early is None and not answered:
            raise ExtractionError(
                f"{path.name}: extraction did not finish within {timeout_s:.0f} s, and the "
                "extractor was killed; the file itself was left untouched"
            ) from None
        raise ExtractionError(
            f"{path.name}: the extractor process died before answering (exit code "
            f"{child.exitcode}); the file itself was left untouched"
        ) from None
    tag, detail = cast("tuple[str, object]", outcome)
    if tag == "ok":
        return cast("Extracted", detail)
    if tag == "refused":
        raise ExtractionError(str(detail))
    raise ExtractionError(f"{path.name}: the extractor died parsing it ({detail})")


class ExtractionError(ValueError):
    """This file's text cannot be had, in a sentence that names the file. The index records it."""


@dataclass(frozen=True)
class Extracted:
    """The text and the one fact the caller must not be able to lose: that it was cut."""

    text: str
    truncated: bool = False


def extract_text(path: Path) -> Extracted:
    """Read one file's searchable text out of it — reading only, ever.

    Every failure is an ``ExtractionError`` naming the path, including the ones that mean "this
    is not the kind of file you said it was" (a renamed zip, a password-protected PDF): the index
    walks a directory nobody curated, so what arrives is whatever the person keeps there.
    """
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ExtractionError(f"cannot open {path}: {exc.strerror or exc}") from exc
    if size > MAX_FILE_BYTES:
        raise ExtractionError(
            f"{path.name} is {size:,} bytes, over the {MAX_FILE_BYTES:,}-byte ceiling this "
            "index reads; nothing of it was opened"
        )
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        supported = " ".join(sorted(SUPPORTED_EXTENSIONS))
        raise ExtractionError(
            f"{path.name} has extension {suffix or '(none)'!r}, which the document index does "
            f"not read; it reads: {supported}"
        )
    try:
        text = _DISPATCH[suffix](path)
    except ExtractionError:
        raise
    except (OSError, ValueError, ET.ParseError, zipfile.BadZipFile, KeyError) as exc:
        # The named-file sentence is the whole point: the panel shows this line in the file's row.
        raise ExtractionError(f"{path.name}: {type(exc).__name__}: {exc}") from exc
    truncated = len(text) > MAX_TEXT_CHARS
    if truncated:
        # Cut at a character boundary and say so — the row's status line will carry the flag.
        text = text[:MAX_TEXT_CHARS]
    if not text.strip():
        # Measured in the real corpus before this shipped: one Desktop PDF (a scanned birth
        # certificate) parsed cleanly and answered zero characters. Indexing it would draw a
        # green ``indexed, 0 chunks`` row for a file retrieval can never find; the honest row
        # is a refusal naming the file, because what a panel must say here is *why* it is empty.
        raise ExtractionError(
            f"{path.name} is readable but yielded no text characters — image-only pages "
            "(a scan) get no text from this build, which does not OCR"
        )
    return Extracted(text=text, truncated=truncated)


# ----------------------------------------------------------------------- plain text

_BOM_UTF8 = b"\xef\xbb\xbf"


def _text_text(path: Path) -> str:
    """`.txt/.md`: bytes out, with an encoding fallback instead of a refusal.

    The three decoders are the three that a French Windows desktop actually produces (the person's
    own machine): UTF-8 (with or without a BOM), cp1252 for anything a pre-Unicode editor wrote,
    and latin-1 last because it accepts every byte — a wrong-but-quiet read of a rare encoding is
    a judgement call, and it beats losing the file; the sentence for it belongs to whoever inspects
    the row, and the index carries the file through either way. NUL bytes in the head mean binary
    wearing a `.txt` name, which is refused rather than indexed as noise.
    """
    data = path.read_bytes()
    if b"\x00" in data[:8192]:
        raise ExtractionError(
            f"{path.name} looks like binary (a NUL byte in its first 8 KiB), not text"
        )
    if data.startswith(_BOM_UTF8):
        data = data[len(_BOM_UTF8) :]
    for encoding in ("utf-8", "cp1252"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = data.decode("latin-1")
    return text.replace("\r\n", "\n").replace("\r", "\n")


# ----------------------------------------------------------------------- HTML

_BLOCK_TAGS = frozenset(
    {
        "p", "br", "div", "li", "ul", "ol", "table", "tr", "td", "th", "section", "article",
        "header", "footer", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6", "dl", "dt",
        "dd", "figure", "figcaption", "main", "nav", "aside", "form", "fieldset", "hr",
    }
)
# What never contributes searchable text. `head` is not on the list: a page's <title> is often the
# best one-line description of it, and the parser below takes only that element out of the head.
_HIDDEN_TAGS = frozenset(
    {"script", "style", "noscript", "template", "svg", "iframe", "object", "embed", "canvas"}
)


class _HtmlText(HTMLParser):
    """Text out of HTML with the machinery dropped.

    The stdlib parser is forgiving by construction — it is what browsers are built on and it
    never raises on bad markup — which is exactly the property wanted for a folder of saved pages.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0
        self._title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
        elif tag == "title":
            self._title = True
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
        elif tag == "title":
            self._title = False
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._title or not self._hidden:
            self.parts.append(data)


# A saved page declares its encoding in the first few hundred bytes; older pages from a French
# desktop declare windows-1252, and decoding those as UTF-8 would replace every accented letter
# with U+FFFD — the same "carry the file through" judgement as the .txt chain, done by asking
# the file what it is instead of guessing a chain.
_CHARSET = re.compile(rb"""<meta[^>]+charset=["']?\s*([A-Za-z0-9_-]+)""", re.IGNORECASE)


def _html_text(path: Path) -> str:
    data = path.read_bytes()
    encoding = "utf-8"
    declared = _CHARSET.search(data[:4096])
    if declared:
        candidate = declared.group(1).decode("ascii", errors="replace")
        try:
            "".encode(candidate)
        except LookupError:
            pass  # a made-up charset is not a licence to fail; utf-8 + replace stays
        else:
            encoding = candidate
    parser = _HtmlText()
    parser.feed(data.decode(encoding, errors="replace"))
    parser.close()
    return _squeeze("".join(parser.parts))


_MULTI_SPACE = re.compile(r"[ \t\f\v]+")
_MANY_NEWLINES = re.compile(r"\n{3,}")


def _squeeze(text: str) -> str:
    """Collapse runs of whitespace without pretending the document had no structure."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _MULTI_SPACE.sub(" ", text)
    text = _MANY_NEWLINES.sub("\n\n", text)
    return "\n".join(line.strip() for line in text.split("\n")).strip()


# ----------------------------------------------------------------------- ZIP-of-XML families


def _zip_member_text(zf: zipfile.ZipFile, name: str) -> str:
    """One member's bytes, ceiling-checked against the *declared* size before it is read."""
    try:
        info = zf.getinfo(name)
    except KeyError as exc:
        raise ExtractionError(
            f"archive has no {name!r} member — not the file its name claims"
        ) from exc
    if info.file_size > MAX_ZIP_MEMBER_BYTES:
        raise ExtractionError(
            f"{name!r} inside the archive declares {info.file_size:,} bytes, over the "
            f"{MAX_ZIP_MEMBER_BYTES:,}-byte ceiling this build reads"
        )
    return zf.read(name).decode("utf-8", errors="replace")


_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_text(path: Path) -> str:
    """The document body: every paragraph's runs, tab and break marks kept.

    Reading every ``w:p`` picks up paragraphs in tables and text boxes too — the shape a real
    document's text actually has — and the paragraph break is what makes the chunker's boundaries
    mean something.
    """
    out: list[str] = []
    with zipfile.ZipFile(path) as zf:
        root = ET.fromstring(_zip_member_text(zf, "word/document.xml"))
        for para in root.iter(f"{_W_NS}p"):
            buf: list[str] = []
            for node in para.iter():
                if node.tag == f"{_W_NS}t":
                    buf.append(node.text or "")
                elif node.tag == f"{_W_NS}tab":
                    buf.append("\t")
                elif node.tag in (f"{_W_NS}br", f"{_W_NS}cr"):
                    buf.append("\n")
            line = "".join(buf).strip()
            if line:
                out.append(line)
    return "\n".join(out)


_X_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _sheet_order(name: str) -> tuple[int, str]:
    """`sheet12.xml` sorts after `sheet2.xml` — the numeric part is a number, not text."""
    match = re.search(r"(\d+)\.xml$", name)
    return (int(match.group(1)) if match else -1, name)


def _xlsx_text(path: Path) -> str:
    """Cells out of each worksheet, with shared strings resolved and the sheet name kept as a line.

    The shared-string indirection is the one trap: ``<c t="s"><v>17</v></c>`` is not a number, it
    is a pointer into ``xl/sharedStrings.xml``, and indexing the pointer would embed the digit 17
    where the workbook said "Quarterly forecast". The pointer can also lie — a token that is not
    a number, or a number past the end of the table (a workbook truncated mid-write) — and both
    lies degrade to the raw token in the cell: one bad pointer is not a reason to refuse the
    whole workbook (the 2026-11-12 audit found the second spelling raising a raw IndexError past
    ``extract_text``'s every-failure-is-an-``ExtractionError`` door).
    """
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            si_root = ET.fromstring(_zip_member_text(zf, "xl/sharedStrings.xml"))
            for si in si_root.iter(f"{_X_NS}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{_X_NS}t")))
        sheet_names: list[str] = []
        if "xl/workbook.xml" in names:
            wb = ET.fromstring(_zip_member_text(zf, "xl/workbook.xml"))
            sheet_names = [
                sheet.get("name", "") for sheet in wb.iter(f"{_X_NS}sheet")
            ]
        out: list[str] = []
        sheet_members = sorted(
            (n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")),
            key=_sheet_order,
        )
        for index, member in enumerate(sheet_members):
            label = sheet_names[index] if index < len(sheet_names) else ""
            if label:
                out.append(f"[{label}]")
            root = ET.fromstring(_zip_member_text(zf, member))
            for row in root.iter(f"{_X_NS}row"):
                cells: list[str] = []
                for cell in row.iter(f"{_X_NS}c"):
                    kind = cell.get("t")
                    if kind == "s":
                        v = cell.find(f"{_X_NS}v")
                        raw = v.text if v is not None else None
                        try:
                            cells.append(shared[int(raw or "")])
                        except (ValueError, IndexError):
                            # Either lie the pointer can tell degrades to its own token:
                            # ``xyz`` never named a string, and neither does 7 in a table of 3.
                            cells.append(raw or "")
                    elif kind == "inlineStr":
                        cells.append(
                            "".join(t.text or "" for t in cell.iter(f"{_X_NS}t"))
                        )
                    else:
                        v = cell.find(f"{_X_NS}v")
                        if v is not None and v.text:
                            cells.append(v.text)
                if cells:
                    out.append(" | ".join(cells))
    return "\n".join(out)


_A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_SLIDE_MEMBER = re.compile(r"ppt/slides/slide(\d+)\.xml$")


def _pptx_text(path: Path) -> str:
    """Visible text of each slide, in slide-number order.

    `notesSlides/` deliberately does not enter: those are the presenter's private notes, and the
    person's question — *which deck says X* — is answered by what was on screen.
    """
    out: list[str] = []
    with zipfile.ZipFile(path) as zf:
        numbered: list[tuple[int, str]] = []
        for name in zf.namelist():
            match = _SLIDE_MEMBER.search(name)
            if match:
                numbered.append((int(match.group(1)), name))
        for _, member in sorted(numbered):
            root = ET.fromstring(_zip_member_text(zf, member))
            for para in root.iter(f"{_A_NS}p"):
                line = "".join(
                    node.text or "" for node in para.iter(f"{_A_NS}t")
                ).strip()
                if line:
                    out.append(line)
    return "\n".join(out)


_TEXT_NS = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"


def _odf_text(path: Path) -> str:
    """Paragraphs out of an ODF text/spreadsheet/presentation archive.

    All three families keep their prose in ``text:p`` (and headings in ``text:h``) inside
    ``content.xml`` — for a spreadsheet those paragraphs live inside the table cells, which is
    exactly where the searchable text of an .ods is — so one walk answers all three.
    `itertext` covers runs and tab/line marks without their tails escaping the paragraph.
    """
    out: list[str] = []
    with zipfile.ZipFile(path) as zf:
        root = ET.fromstring(_zip_member_text(zf, "content.xml"))
        # One walk in document order, so a heading keeps its place among the paragraphs instead of
        # being hoisted by a pass that collected every <text:h> first.
        for node in root.iter():
            if node.tag in (f"{_TEXT_NS}p", f"{_TEXT_NS}h"):
                line = "".join(node.itertext()).strip()
                if line:
                    out.append(line)
    return "\n".join(out)


# ----------------------------------------------------------------------- PDF


def _pdf_text(path: Path) -> str:
    """Pages out with pypdf, and a password is a fact about the file, not a challenge.

    The broad ``Exception`` around a single page is deliberate and narrow in effect: pypdf reaches
    for several exception types on malformed page content — none of them descendants of one class
    worth naming — and the decision the caller cares about is only ever *this page cost us the
    file's read*, reported as a sentence. A backend that crashed on one weird page in a 115-PDF
    folder would be the ADR-160 lesson repeated: one exotic document must not end the run.
    """
    from pypdf import PdfReader  # deferred — see the note above the extension table

    try:
        reader = PdfReader(str(path), strict=False)
    except Exception as exc:
        # A malformed file fails at the constructor, before any page exists: the whole-file
        # sentence, not a page number. Broad because ``PdfReadError`` is pypdf's *documented*
        # failure and not its only one (``NotImplementedError`` for an exotic filter is a
        # ``RuntimeError``, and the wrapper in ``extract_text`` cannot name them all) — the
        # caller's only question is whether this file gave up its text.
        raise ExtractionError(f"{path.name} is not a readable PDF ({exc})") from exc
    if reader.is_encrypted:
        raise ExtractionError(
            f"{path.name} is password-protected; this build never tries to open one"
        )
    pages: list[str] = []
    for number, page in enumerate(reader.pages, start=1):
        try:
            pages.append(page.extract_text() or "")
        except Exception as exc:
            raise ExtractionError(
                f"{path.name}: page {number} could not be read ({type(exc).__name__})"
            ) from exc
    return "\n".join(pages)


_DISPATCH = {
    ".txt": _text_text,
    ".md": _text_text,
    ".html": _html_text,
    ".htm": _html_text,
    ".docx": _docx_text,
    ".xlsx": _xlsx_text,
    ".pptx": _pptx_text,
    ".odt": _odf_text,
    ".ods": _odf_text,
    ".odp": _odf_text,
    ".pdf": _pdf_text,
}
