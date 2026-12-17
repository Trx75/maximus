"""Extraction for the ten formats v1 reads, and the refusals around them (ADR-161).

Every fixture here is **built by the test**, in pytest's ``tmp_path`` — no file under the
person's Desktop is opened by this file, and nothing is checked in that a scanner could be
blamed for later. The ZIP families are assembled member by member with ``zipfile`` exactly the
way ADR-156/159 read untrusted archives: through the ZIP API, never extracted to disk. The PDF
fixture comes from ``maximus/rag/selftest.py`` — the same function the packaged build's own check
calls, so the byte layout is spelled once — and the encrypted one through pypdf's own writer,
because the fact under test is the refusal, not the encryption.

What these tests pin, in the person's own terms: the extension allow-list is what turns their
1 258-file Desktop into ~200 documents **without opening the others**, and a file that will not
give up its text (renamed zip, password PDF, binary wearing a ``.txt`` name) comes back as one
sentence naming the file. The last three fixtures exercise the **guarded** call in a real
spawned child process — the only tier in this file that pays a process (~1.4 s each, measured),
because the isolation is the contract there and faking the queue would test nothing.
"""

from __future__ import annotations

import contextlib
import hashlib
import zipfile
from pathlib import Path

import pytest
from pypdf import PdfWriter

from maximus.rag import extract
from maximus.rag.extract import ExtractionError, extract_text, extract_text_guarded
from maximus.rag.selftest import synthetic_pdf_with_text


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


# ----------------------------------------------------------------------- the allow-list


def test_legacy_binary_office_is_refused_by_name_not_dropped_silently(tmp_path: Path) -> None:
    """.doc is the format this person really has two of — the refusal has to say so.

    A silent skip would leave them wondering which files "the index missed"; the sentence names
    the extension and lists what v1 does read.
    """
    path = _write(tmp_path, "ancien rapport.doc", b"\xd0\xcf\x11\xe0ole-ish")
    with pytest.raises(ExtractionError) as caught:
        extract_text(path)
    message = str(caught.value)
    assert "'.doc'" in message
    assert ".pdf" in message  # lists what IS read, so the gap is navigable


def test_the_size_ceiling_fires_on_stat_before_anything_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The over-ceiling refusal says *nothing of it was opened* — so it must precede reading.

    Monkeypatched down to keep the test fast; the shipped 100 MiB is measured against their
    corpus (largest text-bearing file 37 MB) and rides the ROADMAP row's numbers.
    """
    monkeypatch.setattr(extract, "MAX_FILE_BYTES", 16)
    path = _write(tmp_path, "gros.txt", b"x" * 40)
    with pytest.raises(ExtractionError) as caught:
        extract_text(path)
    assert "nothing of it was opened" in str(caught.value)


def test_truncation_is_a_flag_the_caller_cannot_lose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More text than the ceiling: cut it, and set the flag so the row can say so."""
    monkeypatch.setattr(extract, "MAX_TEXT_CHARS", 8)
    path = _write(tmp_path, "long.txt", b"abcdefghij")
    extracted = extract_text(path)
    assert extracted.text == "abcdefgh"
    assert extracted.truncated is True


def test_the_extension_check_runs_before_the_reader_not_after(tmp_path: Path) -> None:
    """A ``.docx`` that is really a plain zip must fail as *this extension*, not as XML noise.

    The person's folder is nobody's curated archive; renamed files are the shape of real corpora.
    """
    path = tmp_path / "mensonge.docx"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("hello.txt", "juste du texte")
    with pytest.raises(ExtractionError) as caught:
        extract_text(path)
    assert "word/document.xml" in str(caught.value)


# ----------------------------------------------------------------------- plain text


def test_utf8_with_a_bom_survives_without_the_bom(tmp_path: Path) -> None:
    path = _write(tmp_path, "bom.txt", b"\xef\xbb\xbfBonjour la vie")
    assert extract_text(path).text == "Bonjour la vie"


def test_cp1252_bytes_decode_to_the_accented_letters_they_are(tmp_path: Path) -> None:
    """The pre-Unicode default of a French Windows desktop: ``0xE9`` is é, not an error."""
    path = _write(tmp_path, "ancien.txt", b"camp\xe9 caf\xe9 r\xe9sum\xe9")
    assert extract_text(path).text == "campé café résumé"


def test_bytes_nothing_else_accepts_still_come_through_as_latin1(tmp_path: Path) -> None:
    """``0x81`` is undefined even in cp1252 — latin-1 last loses nothing; the row keeps the file.

    A quietly-misdecoded rare encoding beats a lost file at this tier; whoever inspects the row
    judges the text, and the index carries the file through either way.
    """
    path = _write(tmp_path, "bizarre.txt", b"caf\xe9\x81 suite")
    assert extract_text(path).text.startswith("café\x81")


def test_binary_wearing_a_txt_name_is_refused_not_indexed_as_noise(tmp_path: Path) -> None:
    path = _write(tmp_path, "faux.txt", b"a\x00b\x00c")
    with pytest.raises(ExtractionError) as caught:
        extract_text(path)
    assert "binary" in str(caught.value)


def test_line_endings_are_normalised_to_newlines(tmp_path: Path) -> None:
    path = _write(tmp_path, "windows.txt", b"un\r\ndeux\r trois")
    assert extract_text(path).text == "un\ndeux\n trois"


# ----------------------------------------------------------------------- HTML


def test_html_keeps_the_prose_and_the_title_and_drops_the_machinery(tmp_path: Path) -> None:
    """A saved page's text is its prose; its scripts and styles are not answers to anything.

    The ``&eacute;`` entity arriving as é is the ``convert_charrefs`` contract — saved pages from
    a browser are entity-heavy, and indexing ``&eacute;`` would answer nobody.
    """
    html = (
        "<html><head><title>Page sauvegardée</title>"
        "<style>body { color: red; }</style>"
        "<script>var cache = 'jamais searchable';</script></head>"
        "<body><h1>Résultats</h1><p>caf&eacute; &amp; thé</p>"
        "<div>Ligne<br>suivante</div></body></html>"
    )
    path = _write(tmp_path, "page.html", html.encode("utf-8"))
    text = extract_text(path).text
    assert "Page sauvegardée" in text
    assert "café & thé" in text
    assert "color: red" not in text
    assert "jamais searchable" not in text


def test_a_saved_page_declaring_windows_1252_is_read_as_accented_text(tmp_path: Path) -> None:
    """A pre-UTF-8 page says what it is; honouring that keeps é an é instead of U+FFFD."""
    html = (
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=windows-1252">'
        "<title> Ancienne page </title></head><body><p>café crème</p></body></html>"
    )
    path = _write(tmp_path, "ancienne.html", html.encode("cp1252"))
    text = extract_text(path).text
    assert "café crème" in text
    assert "�" not in text


def test_broken_html_is_forgiven_because_saved_pages_are_broken(tmp_path: Path) -> None:
    """The stdlib parser never raises on bad markup — the property a folder of saved pages needs."""
    path = _write(tmp_path, "cassé.html", b"<p>un<p>deux<p>sans fermeture")
    text = extract_text(path).text
    assert "un" in text and "deux" in text and "sans fermeture" in text


# ----------------------------------------------------------------------- OOXML


def _zip(path: Path, members: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, body in members.items():
            zf.writestr(name, body)
    return path


def test_docx_paragraphs_runs_tabs_and_breaks(tmp_path: Path) -> None:
    """Word text lives in ``w:p`` runs; tabs and breaks keep their marks so lines stay lines."""
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    path = _zip(
        tmp_path / "note.docx",
        {
            "word/document.xml": (
                f'<w:document xmlns:w="{w}"><w:body>'
                "<w:p><w:r><w:t>Bonjour</w:t></w:r><w:r><w:tab/>"
                "<w:t>le monde</w:t></w:r></w:p>"
                "<w:p><w:r><w:t>Premiere</w:t></w:r><w:r><w:br/>"
                "<w:t>Seconde</w:t></w:r></w:p>"
                "<w:p/>"
                "<w:p><w:r><w:instrText>CHAMPPRIVE</w:instrText></w:r></w:p>"
                "</w:body></w:document>"
            )
        },
    )
    text = extract_text(path).text
    assert "Bonjour\tle monde" in text
    assert "Premiere\nSeconde" in text
    assert "CHAMPPRIVE" not in text  # a field instruction is not visible text


def test_xlsx_shared_strings_numbers_and_sheet_order(tmp_path: Path) -> None:
    """The one trap of this format: ``t="s"`` is a pointer into sharedStrings, not a number.

    Indexing the raw ``0`` would embed the digit where the workbook said "Trimestriel". The
    sheet-name label line and the numeric sheet-member order ride the same fixture because
    both are what make a spreadsheet's text navigable in a results row.
    """
    x = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    path = _zip(
        tmp_path / "budget.xlsx",
        {
            "xl/workbook.xml": (
                f'<workbook xmlns="{x}"><sheets><sheet name="Prévisions"/>'
                "<sheet name=\"Annexe\"/></sheets></workbook>"
            ),
            "xl/sharedStrings.xml": (
                f'<sst xmlns="{x}"><si><t>Tri</t><t>mestriel</t></si>'
                f'<si><t>CA 2026</t></si></sst>'
            ),
            "xl/worksheets/sheet2.xml": (
                f'<worksheet xmlns="{x}"><sheetData>'
                '<row><c r="A1" t="s"><v>0</v></c><c r="B1"><v>12000</v></c>'
                '<c r="C1" t="s"><v>1</v></c></row>'
                "</sheetData></worksheet>"
            ),
            "xl/worksheets/sheet10.xml": (
                f'<worksheet xmlns="{x}"><sheetData>'
                '<row><c r="A1" t="inlineStr"><is><t>Annexe fin</t></is></c>'
                '<c r="B1" t="s"><v>xyz</v></c><c r="C1" t="s"><v>7</v></c></row>'
                "</sheetData></worksheet>"
            ),
        },
    )
    text = extract_text(path).text
    assert "[Prévisions]" in text
    assert "Trimestriel | 12000 | CA 2026" in text
    # sheet10 sorts after sheet2 — numeric member order, not lexicographic.
    assert text.index("[Prévisions]") < text.index("Annexe fin")
    assert "xyz" in text  # a dangling pointer degrades to its raw word, not a crash
    # (B5, 2026-11-12 audit) And so does the pointer that IS a number, past the end of a
    # two-entry table: at HEAD that cell raised a raw IndexError out of the zip parser, past
    # extract_text's every-failure-is-an-ExtractionError door and its own refusal sentence.
    assert "Annexe fin | xyz | 7" in text


def test_pptx_slide_order_and_no_private_notes(tmp_path: Path) -> None:
    """Slides sort by number, and the presenter's notes deliberately never enter the index."""
    a = "http://schemas.openxmlformats.org/drawingml/2006/main"
    p = "http://schemas.openxmlformats.org/presentationml/2006/main"

    def slide(body: str) -> str:
        return (
            f'<p:sld xmlns:p="{p}" xmlns:a="{a}"><p:cSld><p:spTree><p:sp><p:txBody>'
            f"<a:p><a:r><a:t>{body}</a:t></a:r></a:p></p:txBody>"
            f"</p:sp></p:spTree></p:cSld></p:sld>"
        )
    path = _zip(
        tmp_path / "deck.pptx",
        {
            "ppt/slides/slide1.xml": slide("Ouverture"),
            "ppt/slides/slide10.xml": slide("Conclusion"),
            "ppt/slides/slide2.xml": slide("Milieu"),
            "ppt/notesSlides/notesSlide1.xml": slide("NOTE PRIVEE du presentateur"),
        },
    )
    text = extract_text(path).text
    assert text.index("Ouverture") < text.index("Milieu") < text.index("Conclusion")
    assert "NOTE PRIVEE" not in text


# ----------------------------------------------------------------------- ODF


def test_odt_headings_keep_their_place_among_paragraphs(tmp_path: Path) -> None:
    """One document-order walk of ``content.xml`` — headings are not hoisted out of the flow."""
    t = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
    path = _zip(
        tmp_path / "rapport.odt",
        {
            "content.xml": (
                '<office:document-content '
                'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
                f'xmlns:text="{t}"><office:body><office:text>'
                f"<text:h>Introduction</text:h>"
                f'<text:p>Un <text:span>mot</text:span> dans un paragraphe</text:p>'
                "</office:text></office:body></office:document-content>"
            )
        },
    )
    text = extract_text(path).text
    assert "Introduction" in text
    assert "Un mot dans un paragraphe" in text
    assert text.index("Introduction") < text.index("Un mot")


# ----------------------------------------------------------------------- PDF


def test_a_real_pdf_gives_up_the_text_it_draws(tmp_path: Path) -> None:
    """The pypdf seam proven end to end: text drawn, text extracted, page after page.

    One fixture proves the whole chain (file bytes → PdfReader → ``extract_text``) against a
    real PDF rather than a mock; the person's 115-PDF corpus rides this same chain at a scale
    the benchmark measures, and their PDFs are the ones that prove *their* files work.

    The fixture is ``maximus/rag/selftest.py``'s, not a copy kept here: ADR-164 gave the packaged
    build the same proof to run against itself, and two spellings of one byte layout is how a
    fixture and a build check start disagreeing.
    """
    path = _write(tmp_path, "simple.pdf", synthetic_pdf_with_text("Extraction fonctionne"))
    assert "Extraction fonctionne" in extract_text(path).text


def test_an_encrypted_pdf_is_a_fact_about_the_file_not_a_challenge(tmp_path: Path) -> None:
    """No password guessing, ever: the refusal sentence, written to the file by pypdf itself."""
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.encrypt("mot-de-passe")
    path = tmp_path / "prive.pdf"
    with path.open("wb") as handle:
        writer.write(handle)
    with pytest.raises(ExtractionError) as caught:
        extract_text(path)
    assert "password-protected" in str(caught.value)


def test_bytes_that_claim_to_be_a_pdf_are_reported_as_such(tmp_path: Path) -> None:
    """The whole-file sentence, not a page number — and not a raw pypdf exception either.

    pypdf's documented ``PdfReadError`` is not its only failure mode, which is why the module
    catches broadly at this seam; this fixture is the regression pin for that decision.
    """
    path = _write(tmp_path, "casser.pdf", b"%PDF-1.7\nrien de structure ici")
    with pytest.raises(ExtractionError) as caught:
        extract_text(path)
    assert "not a readable PDF" in str(caught.value)


def test_a_pdf_that_says_nothing_refuses_instead_of_drawing_a_green_row(tmp_path: Path) -> None:
    """The corpus finding that became a rule: one Desktop PDF (a scanned act of birth) parsed
    cleanly and answered **zero characters**. Indexing it would paint ``indexed, 0 chunks`` —
    success in a panel, invisible to retrieval — so the empty result is a refusal naming the
    file and saying why (no OCR in this build).
    """
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    path = tmp_path / "scan.pdf"
    with path.open("wb") as handle:
        writer.write(handle)
    with pytest.raises(ExtractionError) as caught:
        extract_text(path)
    assert "no text characters" in str(caught.value)
    assert "scan" in str(caught.value)


# ------------------------------------------------------- the guarded call (process wall, ADR-161)


def test_the_guarded_call_returns_the_same_extracted_thing(tmp_path: Path) -> None:
    """Round-trip through a spawned child: same text, same flag, one tag pair over the pipe.

    This costs a real process spawn (~1.4 s measured on this machine) because that *is* the
    contract being tested — the guard's whole protection is that the parse happens somewhere
    else. One spawn here, not one per fixture, is why the rest of this file stays in-process.
    """
    path = _write(tmp_path, "garde.txt", b"Le texte passe le mur du processus.")
    extracted = extract_text_guarded(path)
    assert extracted.text == "Le texte passe le mur du processus."
    assert extracted.truncated is False


def test_the_guard_sends_the_childs_refusal_sentence_back_verbatim(tmp_path: Path) -> None:
    """A refusal born in the child must reach the parent's caller as the same sentence.

    The index row shows this text; if the journey through the pipe changed it, the panel and
    the ``failed`` row would speak a different sentence than the in-process path ever did.
    """
    path = _write(tmp_path, "vieux.doc", b"\xd0\xcf\x11\xe0 legacy OLE bytes")
    with pytest.raises(ExtractionError) as guarded:
        extract_text_guarded(path)
    with pytest.raises(ExtractionError) as plain:
        extract_text(path)
    assert str(guarded.value) == str(plain.value)
    assert ".doc" in str(guarded.value)


def test_a_file_that_never_answers_is_a_timeout_sentence_and_survives_itself(
    tmp_path: Path,
) -> None:
    """``timeout_s`` tiny: the child cannot even boot inside it, so this exercises the kill.

    The measured reason this code exists (one real 27 MB PDF at 300 s and counting) cannot be
    a test fixture — a five-minute test is not a test — so the wall is proven from its cheap
    side: whatever the reason a file does not answer, the caller gets *one sentence*, the
    process is reaped, and the file on disk is byte-identical afterwards, read-only law.
    """
    path = _write(tmp_path, "lent.txt", b"trop court pour etre lu par le fils")
    with pytest.raises(ExtractionError) as caught:
        extract_text_guarded(path, timeout_s=0.01)
    sentence = str(caught.value)
    # Either guard sentence is the correct answer here — which one depends on whether the child
    # was still starting or already gone when the wall came down, and that race is the machine's.
    assert "did not finish within" in sentence or "died before answering" in sentence
    assert path.read_bytes() == b"trop court pour etre lu par le fils"
    assert path.stat().st_mtime_ns  # stat-able, untouched: the kill hit the parser, not the file


# ------------------------------------------------------------------ read-only law (ADR-161)


def _tree_state(root: Path) -> dict[str, tuple[int, int, str]]:
    """Every file under ``root`` as ``(size, mtime_ns, sha256)`` — the fingerprint of an
    untouched tree.
    """
    state: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            state[str(path)] = (
                stat.st_size,
                stat.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    return state


def test_extraction_never_writes_anything_in_the_tree_it_reads(tmp_path: Path) -> None:
    """The person's binding sentence, turned into a filesystem assertion.

    *"do not delete the C:\\Users\\user\\Desktop !!!! … don't delete my stuff !"* is law for this
    module and every caller, and it is testable: extracting a file must not create, change,
    delete or rename anything anywhere near it — not for a file that succeeds, not for one that
    refuses, not through the guarded child process either. The benchmark ran the same assertion
    over their real Desktop (1 264 files scanned, **0** written or created across a 192-file run);
    this is the version that rides every gate. The guarded call is paid on two files only — one
    that answers, one that refuses — because the promise is the same on both paths and a spawn
    per fixture would buy nothing the in-process pass does not already prove.
    """
    corpus = tmp_path / "corpus"
    (corpus / "sous-dossier").mkdir(parents=True)
    _write(corpus, "note.txt", b"Le texte, lu seulement.")
    _write(corpus / "sous-dossier", "deux.md", b"Deuxieme fichier.")
    _write(
        corpus,
        "page.html",
        b"<html><head><title>Titre</title></head><body>Corps de page</body></html>",
    )
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    _zip(
        corpus / "note.docx",
        {
            "word/document.xml": (
                f'<w:document xmlns:w="{w}"><w:body>'
                "<w:p><w:r><w:t>Lecture seule</w:t></w:r></w:p></w:body></w:document>"
            )
        },
    )
    _write(corpus, "simple.pdf", synthetic_pdf_with_text("Lecture seule"))
    _write(corpus, "vieux.doc", b"\xd0\xcf\x11\xe0 legacy OLE bytes")  # refused: not on the list
    _write(corpus / "sous-dossier", "binaire.txt", b"\x00\x00 pas du texte")  # refused: NUL bytes

    before = _tree_state(corpus)
    assert len(before) == 7, "the fixture tree itself is the thing being fingerprinted"

    for path in sorted(corpus.rglob("*")):
        guarded = path.name in {"simple.pdf", "binaire.txt"}
        call = extract_text_guarded if guarded else extract_text
        # A refusal must leave the tree as untouched as a success does.
        with contextlib.suppress(ExtractionError):
            call(path)

    assert _tree_state(corpus) == before
