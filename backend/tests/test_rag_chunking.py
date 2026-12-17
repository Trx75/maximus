"""The chunker's promises, pinned as arithmetic (ADR-161).

Nothing here cares which cap the benchmark finally picks — these tests hold the *properties*
the incremental index depends on, and a property test with exact expected strings is what keeps
the ``(sha256, ordinal)`` point id honest: if the same text ever split differently, every point
id for that file would change and the idempotency rule would quietly re-index the whole corpus.

The caps appearing as numbers inside tests (60, 200, 600) are deliberately **not** the shipped
module constants — the module's own cap is ADR-161's benchmark's to move, and a test that moved
with it would stop pinning anything.
"""

from __future__ import annotations

import pytest

from maximus.rag.chunking import CHUNK_CAP_CHARS, CHUNK_OVERLAP_CHARS, chunk_text


def test_a_document_under_the_cap_is_exactly_one_chunk() -> None:
    """Chunking adds boundaries only where length demands them.

    A short note comes back byte-identical — the common case in a corpus of real files is a
    document that fits in one chunk, and it would be wrong for it to arrive re-hyphenated.
    """
    text = "Note de réunion : décider du budget mardi."
    assert chunk_text(text) == [text]


def test_empty_text_gives_no_chunks_not_a_failure() -> None:
    """A file with no text has no points; the index reports zero chunks, not an error."""
    assert chunk_text("") == []
    assert chunk_text("   \n\n \t\n") == []


@pytest.mark.parametrize(
    ("cap", "overlap"),
    [
        (30, 10),  # a cap this small leaves no context to retrieve
        (60, -1),  # a negative overlap is a backwards window
        (60, 60),  # an overlap that fills the chunk repeats forever
        (60, 61),  # and an overlap wider than the cap says nothing coherent
    ],
)
def test_impossible_cap_and_overlap_are_refused(cap: int, overlap: int) -> None:
    with pytest.raises(ValueError):
        chunk_text("Un texte quelconque.", cap=cap, overlap=overlap)


def test_no_chunk_ever_exceeds_the_cap() -> None:
    """Every shape the extractors actually produce, at one cap, never yields a longer piece.

    The shapes are the ones ``extract.py`` emits: blank-line paragraphs (txt/md), single-newline
    joins (docx/odf/xlsx/pptx), one punctuation-free run-on, and sentence-heavy prose.
    """
    cap = 200
    shapes = [
        "\n\n".join(f"Paragraphe {i} avec du texte suffisant pour depasser." for i in range(9)),
        "abcdefghij" * 90,
        "\n".join(f"Ligne {i} se terminant nettement ici" for i in range(30)),
        " ".join(f"Phrase numero {i} qui se termine." for i in range(40)),
    ]
    for text in shapes:
        chunks = chunk_text(text, cap=cap, overlap=40)
        assert chunks
        assert all(len(c) <= cap for c in chunks), text[:40]


def test_paragraphs_pack_and_the_second_chunk_carries_the_overlap() -> None:
    """Two 500-character paragraphs at cap 600: the first chunk is whole, the next is seeded.

    Pinned to the exact strings rather than a property because this is the arithmetic behind
    the overlap: 600 - 1 join - 500 unit = 99 characters of seed, taken verbatim from the tail
    of the closed chunk.
    """
    first, second = "a" * 500, "b" * 500
    chunks = chunk_text(f"{first}\n\n{second}", cap=600, overlap=200)
    assert chunks == [first, first[-99:] + "\n" + second]
    assert all(len(c) <= 600 for c in chunks)


def test_a_run_on_blob_hard_slices_with_the_exact_overlap() -> None:
    """Text with no boundary at all is sliced by step = cap - overlap, so no span is orphaned.

    A 4 000-character mark with no spaces or periods is the worst case the chunker can meet
    (one spreadsheet blob, one run-on OCR page); at 1 800/200 the slice step must land at 0,
    1 600 and 3 200, and the 200 shared characters must be real overlap, not coincidence.

    The *last* chunk is pinned as seed + unit and not as the bare slice, because that is the
    asymmetry the packing owns: a full-cap unit leaves no room for a seed (its own slice step
    already overlaps), while a short final unit leaves room and must be seeded — an overlap
    this code skips where it can fit is a bug.
    """
    blob = "abcdefghij" * 400
    chunks = chunk_text(blob)
    assert chunks == [
        blob[0:1800],
        blob[1600:3400],
        blob[3200:3400] + "\n" + blob[3200:4000],
    ]
    assert chunks[1][:CHUNK_OVERLAP_CHARS] == chunks[0][-CHUNK_OVERLAP_CHARS:]
    assert chunks[2][:CHUNK_OVERLAP_CHARS] == chunks[1][-CHUNK_OVERLAP_CHARS:]


def test_zero_overlap_repeats_nothing() -> None:
    """``overlap=0`` is a legal choice the slice arithmetic must honour exactly.

    Somebody benchmarking retrieval quality will want the no-overlap column; a seed that crept
    in anyway would silently double-count text at every boundary.
    """
    blob = "abcdefghij" * 400
    chunks = chunk_text(blob, overlap=0)
    assert chunks == [blob[0:1800], blob[1800:3600], blob[3600:4000]]


def test_short_sentences_stay_grouped_and_the_overlap_is_word_aligned() -> None:
    """"Voir tableau 3. Détails suit." is one unit — and seeds start at a word.

    The first sentence group (52 chars under cap 60 after the seed) joins two sentences; the
    chunk boundary then seeds the next chunk with a tail cut forward to a word boundary, never
    mid-word, so both chunks match on whole words.
    """
    first = "Alpha bravo charlie delta echo."
    second = "Foxtrot golf hotel india juliet."
    third = "Kilo lima mike november oscar."
    chunks = chunk_text(f"{first} {second} {third}", cap=60, overlap=20)
    assert chunks[0] == first
    assert chunks[1] == "charlie delta echo.\n" + second
    assert chunks[2] == "hotel india juliet.\n" + third
    assert all(len(c) <= 60 for c in chunks)
    assert all(s in chunks[i] for i, s in enumerate((first, second, third)))


def test_single_newline_joins_get_line_boundaries_not_hard_slices() -> None:
    """The docx/odf/odp extractors join paragraphs with ONE newline — the ladder must see it.

    If the ladder only knew blank-line paragraphs, this whole document would be one paragraph
    and the first cut in it would be a hard slice; here every 29-character line must survive
    whole inside some chunk.
    """
    lines = [f"Ligne numero {i} termine bien ici" for i in range(1, 21)]
    chunks = chunk_text("\n".join(lines), cap=200, overlap=50)
    assert len(chunks) > 1
    assert all(len(c) <= 200 for c in chunks)
    for line in lines:
        assert any(line in chunk for chunk in chunks)


def test_the_split_is_deterministic() -> None:
    """The same text splits the same way twice — the whole ``(sha256, ordinal)`` rule rests on it.

    A file's chunks are re-used across index runs exactly while this holds; one unstable cut in
    this module would re-embed the corpus on every run and orphan points under old ids.
    """
    text = " ".join(f"Phrase {i} qui finit par un point." for i in range(50)) + "\n\n" + "x" * 3000
    assert chunk_text(text) == chunk_text(text)


def test_the_shipped_constants_survive_any_validation_this_file_assumes() -> None:
    """The module's own sanity assert, mirrored: overlap fits inside cap, cap is a sane size.

    The benchmark (ADR-161) is allowed to move these numbers; it is not allowed to move them
    into shapes these tests' assumptions — and the slice arithmetic above — would reject.
    """
    assert 50 <= CHUNK_CAP_CHARS <= 4000
    assert 0 <= CHUNK_OVERLAP_CHARS < CHUNK_CAP_CHARS
