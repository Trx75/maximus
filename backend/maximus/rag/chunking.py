"""Where one document's text becomes several searchable pieces (ADR-161).

The caps in this file are **measured, not guessed** — that was ADR-160's stated reason for
splitting the series, and the benchmark against the person's real corpus is what settles them.
What the chunker itself promises whatever the numbers end up being:

* a chunk never exceeds ``CHUNK_CAP_CHARS``;
* cuts are taken at the finest boundary the text actually offers, in the order
  **blank line → line → sentence → hard slice**, so a ``.docx`` whose extractor joined paragraphs
  with single newlines still gets cut between paragraphs and not mid-word;
* consecutive chunks overlap by up to ``CHUNK_OVERLAP_CHARS``, rounded to a word boundary, so an
  answer sitting across a boundary is findable from either side;
* the split is deterministic — the same text gives the same pieces in the same order, which is
  what makes ``(sha256, ordinal)`` a stable point id for the incremental rule.

Why the cap is in **characters** and not tokens: this build ships no tokenizer (that would be a
second model's vocabulary pulled into the core for arithmetic), nomic's window is 8 192 tokens —
two orders of magnitude above any retrieval-quality cap — and the number a person can reason
about in a panel row is a character count.
"""

from __future__ import annotations

import re

#: The cap the benchmark against this person's real corpus settled on (2026-11-08: 143 documents
#: that answered, 3.7 M characters between them, each candidate cap run over the same text).
#:
#:   cap 1 200 → 3 811 chunks, mean 1 054 chars → 26.5 min to embed this corpus on this CPU
#:   cap 1 800 → 2 504 chunks, mean 1 564 chars → 17.4 min                     ← shipped
#:   cap 2 400 → 1 903 chunks, mean 2 030 chars → 13.2 min
#:
#: What the three lines actually say is that the boundary ladder packs as well at 1 800 as at
#: 2 400 — a mean **86.9 %** of the cap against 84.6 % — so the smaller cap wastes no room; what
#: it costs is 601 extra points and 4 minutes on a corpus whose whole first index is under twenty
#: minutes. That makes the cap a precision call, not a cost call, and it is made on the precision
#: side deliberately: paragraph-sized pieces (300-400 words), two orders of magnitude inside the
#: embedder's window, and the sharper choice stays right while the retrieval-*quality* question
#: this benchmark measured but did not settle (see the note in ``embedder.py``) is answered by
#: 162/163's queries against the person's own collection.
CHUNK_CAP_CHARS = 1800
#: Held at 200 through the whole benchmark — the run varied caps, **not** overlaps, and this file
#: says so rather than implying the overlap was measured too. 200 characters is ~11 % of the cap,
#: cut to a word boundary by ``_tail``: enough to carry an answer that straddles a cut, small
#: enough that re-embedding ~11 % more text is noise inside a 17-minute first index.
CHUNK_OVERLAP_CHARS = 200

assert CHUNK_OVERLAP_CHARS < CHUNK_CAP_CHARS, "an overlap that fills a chunk repeats forever"

# A paragraph boundary in the shape every extractor in ``extract.py`` leaves behind.
_PARAGRAPH = re.compile(r"\n[ \t]*\n")
# A sentence end: terminator plus any closing quote or bracket, seen at whitespace or end of text.
# Deliberately simple — this is a *split hint*, not a grammar; "M." and "Mme." cut a little
# early, which costs one slightly short chunk and can never mangle the text.
_SENTENCE_END = re.compile(r"[.!?…][\"'”»')\]]*(?=\s|$)")


def chunk_text(
    text: str,
    cap: int = CHUNK_CAP_CHARS,
    overlap: int = CHUNK_OVERLAP_CHARS,
) -> list[str]:
    """Deterministic, bounded, overlapping pieces of one document's text.

    Text that is empty after stripping gives ``[]`` — a chunker property, not a product promise:
    a file with no text at all never reaches this tier as text anymore, because the extractor
    refuses an empty yield with a sentence naming the file (ADR-161, measured on a scanned PDF).
    """
    text = text.strip()
    if not text:
        return []
    if cap < 50:
        msg = f"a {cap}-character chunk cap leaves no room for context to live in"
        raise ValueError(msg)
    if not 0 <= overlap < cap:
        msg = "chunk overlap must be at least 0 and smaller than the chunk cap"
        raise ValueError(msg)

    chunks: list[str] = []
    current = ""
    for unit in _units(text, cap, overlap):
        if current and len(current) + 1 + len(unit) > cap:
            chunks.append(current)
            # The next chunk starts with a word-aligned tail of the one just closed — shrunk to
            # whatever room the incoming unit leaves, and nothing at all when the unit fills a cap.
            room = cap - 1 - len(unit)
            current = _tail(current, min(overlap, max(0, room)))
        current = f"{current}\n{unit}" if current else unit
    if current:
        chunks.append(current)
    return [c for c in (c.strip() for c in chunks) if c]


def _units(text: str, cap: int, overlap: int) -> list[str]:
    """Packing units for the chunk loop, none longer than ``cap``.

    The whole ladder runs here: blank-line paragraphs where they fit, then lines, then sentences,
    then a hard slice with the standing overlap — the last step only for text with no boundary
    left in it at all (one 4 000-character run-on, or a spreadsheet row blob).
    """
    units: list[str] = []
    _pack(text, cap, overlap, units)
    return units


def _pack(block: str, cap: int, overlap: int, out: list[str]) -> None:
    """Append pieces of ``block`` that fit under ``cap``, descending the boundary ladder.

    Each level splits only the blocks that are still too big, so a two-paragraph docx body under
    the cap stays exactly one unit — chunking adds boundaries only where length demands them.
    A recursion terminates because every part it recurses into is a strict substring.
    """
    if len(block) <= cap:
        out.append(block)
        return

    if _PARAGRAPH.search(block):
        parts, join = [p.strip() for p in _PARAGRAPH.split(block) if p.strip()], "\n"
    elif "\n" in block:
        parts, join = [ln.strip() for ln in block.split("\n") if ln.strip()], "\n"
    else:
        sentences = _sentences(block, cap)
        parts, join = sentences, " "

    if len(parts) <= 1:
        # Nothing finer this text offers — slice it, overlapping, so no span is unreachable.
        step = max(1, cap - overlap)
        for start in range(0, len(block), step):
            piece = block[start : start + cap].strip()
            if piece:
                out.append(piece)
        return

    current = ""
    for part in parts:
        if len(part) > cap:
            if current:
                out.append(current)
                current = ""
            _pack(part, cap, overlap, out)
            continue
        if current and len(current) + 1 + len(part) > cap:
            out.append(current)
            current = part
        else:
            current = f"{current}{join}{part}" if current else part
    if current:
        out.append(current)


def _sentences(para: str, cap: int) -> list[str]:
    """Cut at sentence ends, greedily — consecutive short sentences stay together.

    "Voir tableau 3. Détails ci-dessous." is one unit; cutting at every terminator would waste
    most of a chunk each time. Each piece is the longest run of whole sentences that fits under
    ``cap``; when one sentence is over cap on its own it is emitted whole for ``_pack`` to hard-
    slice, because inventing a mid-sentence cut here would pre-empt the level that owns overlap.
    """
    bounds = [m.end() for m in _SENTENCE_END.finditer(para) if m.end() > 0]
    if not bounds or bounds[-1] < len(para):
        # A final sentence with no terminator still ends — at the end of the paragraph.
        bounds.append(len(para))

    pieces: list[str] = []
    start = 0
    while start < len(para):
        chosen = start
        for bound in bounds:
            if bound <= start:
                continue
            if bound - start > cap:
                break
            chosen = bound
        if chosen == start:
            chosen = next((b for b in bounds if b > start), len(para))
        pieces.append(para[start:chosen].strip())
        start = chosen
    return [p for p in pieces if p]


def _tail(text: str, chars: int) -> str:
    """The last ``chars`` characters of ``text``, cut forward to a word boundary.

    An overlap that starts mid-word seeds the next chunk with a fragment that matches nothing;
    a slightly shorter overlap matches whole words, which is the trade this makes.
    """
    if chars <= 0:
        return ""
    if len(text) <= chars:
        cut = 0
    else:
        cut = len(text) - chars
        candidates = [i for i in (text.find(" ", cut), text.find("\n", cut)) if i != -1]
        cut = min(candidates) + 1 if candidates else cut
    return text[cut:].strip()
