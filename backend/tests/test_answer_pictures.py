"""A picture an answer points at: what gets read, what gets refused, and what is never said.

The feature is one sentence — the model writes a chart into the working directory and the person
sees it — and the interesting failures are all in the half that decides *which* file. A reference in
model text is a claim about the disk, and the claim is the only thing this module is given before it
opens something. So the tests below are mostly about refusals, and about the words of a refusal: a
sentence that prints the directory the answer pointed at would be this window leaking a location it
was never given, which is the rule ``store/attachments.py`` states for the other direction.

Nothing here paints. Painting is ``ResultPicture.tsx``'s problem, and the wire shape is
``ToolImage``, which the tool-picture tests already cover.
"""

from __future__ import annotations

import base64
import struct
import zlib
from pathlib import Path

import pytest

from maximus.answer_pictures import (
    MAX_ANSWER_IMAGE_BYTES,
    MAX_ANSWER_IMAGE_TOTAL_BYTES,
    MAX_ANSWER_IMAGES,
    MAX_ANSWER_PROBLEMS,
    answer_pictures,
    answer_pictures_hook,
)
from maximus.mcp.client import (
    MAX_RESULT_IMAGE_BYTES,
    MAX_RESULT_IMAGE_TOTAL_BYTES,
    MAX_RESULT_IMAGES,
)

# The reply that prompted the module, kept verbatim apart from the directory. Measured 2026-10-28 in
# the dev window's own store: this is what the model wrote, and the window drew a chip and no image.
NUTELLA = (
    "Le fichier est bien là (`{root}/nutella_prix.png`, 28,7 Ko).\n\n"
    "![Graphique des prix du Nutella](file:///{root}/nutella_prix.png)\n\n"
    "Si l'image ne s'affiche pas dans votre interface, deux solutions rapides :"
)


def _png() -> bytes:
    """A real one-pixel PNG, built here rather than pasted in.

    This module never decodes a picture, so a header would be enough — but a fixture that is a real
    file is the one that cannot rot into something the reader would be wrong about.
    """

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body))
            + kind
            + body
            + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"\x00\x10\x20\x30")
    signature = b"\x89PNG\r\n\x1a\n"
    return signature + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


def _head(magic: bytes, filler: bytes = b"x" * 64) -> bytes:
    """A file that starts as one type and is filler after it.

    The reader looks at the first 32 bytes and nowhere else, so this is exactly what it sees; the
    window's own tests are where a picture has to be decodable.
    """
    return magic + filler


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


# ------------------------------------------------------------------ what becomes a picture


def test_the_reply_that_prompted_this_module_becomes_a_picture(workspace: Path) -> None:
    (workspace / "nutella_prix.png").write_bytes(_png())
    text = NUTELLA.format(root=workspace.as_posix())

    found = answer_pictures(text, workspace)

    assert len(found.images) == 1
    assert found.problems == ()
    image = found.images[0]
    assert image.mime == "image/png"
    assert image.size_bytes == (workspace / "nutella_prix.png").stat().st_size
    assert base64.b64decode(image.data) == _png()


def test_a_relative_reference_is_read_from_the_working_directory(workspace: Path) -> None:
    (workspace / "sub").mkdir()
    (workspace / "sub" / "chart.png").write_bytes(_png())

    found = answer_pictures("![prix](sub/chart.png)", workspace)

    assert [image.mime for image in found.images] == ["image/png"]
    assert found.problems == ()


def test_a_dot_slash_and_a_bare_name_are_the_same_file(workspace: Path) -> None:
    (workspace / "chart.png").write_bytes(_png())

    assert (
        answer_pictures("![a](./chart.png)", workspace).images
        == answer_pictures("![a](chart.png)", workspace).images
    )


@pytest.mark.skipif(not Path("C:/").exists(), reason="a bare drive letter is a Windows shape")
def test_a_bare_windows_path_with_backslashes_is_read(workspace: Path) -> None:
    (workspace / "chart.png").write_bytes(_png())

    found = answer_pictures(f"![a]({workspace}\\chart.png)", workspace)

    assert [image.mime for image in found.images] == ["image/png"]


def test_a_title_on_the_reference_does_not_hide_it(workspace: Path) -> None:
    (workspace / "chart.png").write_bytes(_png())

    assert len(answer_pictures('![a](chart.png "the prices")', workspace).images) == 1


def test_several_references_in_one_answer_all_arrive_in_order(workspace: Path) -> None:
    for name, magic in (
        ("a.png", _png()),
        ("b.gif", _head(b"GIF89a")),
        ("c.webp", _head(b"RIFF\x00\x00\x00\x00WEBP")),
    ):
        (workspace / name).write_bytes(magic)

    found = answer_pictures("![a](a.png) ![b](b.gif) ![c](c.webp)", workspace)

    assert [image.mime for image in found.images] == ["image/png", "image/gif", "image/webp"]


def test_the_types_the_window_paints_are_the_types_recognised(workspace: Path) -> None:
    cases = {
        "a.png": (_png(), "image/png"),
        "a.jpg": (_head(b"\xff\xd8\xff\xe0"), "image/jpeg"),
        "a.gif": (_head(b"GIF87a"), "image/gif"),
        "a.webp": (_head(b"RIFF\x00\x00\x00\x00WEBP"), "image/webp"),
        "a.avif": (_head(b"\x00\x00\x00 ftypavif"), "image/avif"),
        "a.svg": (
            b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>',
            "image/svg+xml",
        ),
    }
    # One call per type, so a type that stopped being recognised names itself in the failure rather
    # than showing up as a count. Six in one answer would also hit the per-answer ceiling, which is
    # its own test below.
    for name, (body, mime) in cases.items():
        (workspace / name).write_bytes(body)
        found = answer_pictures(f"![x]({name})", workspace)
        assert [image.mime for image in found.images] == [mime], found.problems
        assert found.problems == ()


def _two_frame_gif() -> bytes:
    """A real two-frame looping GIF89a, assembled here rather than pasted in.

    Header, a two-entry global colour table, the NETSCAPE2.0 application block that says
    "loop forever", two graphic-control-and-frame pairs, the trailer — the shape of an
    animation, not a magic prefix with filler, for the reason ``_png()`` states: a fixture
    the reader could be wrong about is worse than a small one. Whether this byte sequence
    DECODES is the window's tier; on the gate machine it was checked one level down with a
    withdrawn Tk root reading the same bytes (ADR-197), so the word "real" here is
    measured, not asserted.
    """
    header = (
        b"GIF89a"
        + struct.pack("<HH", 1, 1)  # one by one
        + b"\x80\x00\x00"  # global colour table, two entries
        + b"\x00\x00\x00\xff\xff\xff"  # black, then white
    )
    # Application extension: 0x21 0xFF, the 11-byte identifier, then a THREE-byte sub-block
    # (sub-block id 1, loop count 0 = forever) and its block terminator — the terminator was
    # missing in the first take of this fixture and a withdrawn Tk root refused the whole
    # file ("no image data for this index"), which is exactly the witness the docstring
    # promises: the decoder grading it, not the author.
    loop = b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"

    def frame() -> bytes:
        return (
            b"\x21\xf9\x04\x04\x0a\x00\x00\x00"  # graphic control, 100 ms, no dispose
            b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00"  # full-size image descriptor
            b"\x02\x02D\x01\x00"  # LZW minimum code size, one block, terminator
        )

    return header + loop + frame() + frame() + b"\x3b"


def test_an_animated_gif_rides_through_byte_for_byte(workspace: Path) -> None:
    """Motion is bytes like any other: the sniffer never looks past the header.

    ADR-197's witness, and a testimony pin rather than a mechanism pin — the passage was
    built in ADR-191 and had no witness naming motion until the person asked for animated
    files by name. The loop block is invisible to the thirty-byte sniff, and between
    ``read_bytes`` at the door and the ``<img>`` at the paint there is exactly one
    transform, base64, which is why the decode-back below is the whole claim: what moves in
    the answer is byte-for-byte the file that left the working directory.
    """
    gif = _two_frame_gif()
    (workspace / "spin.gif").write_bytes(gif)

    found = answer_pictures("![spin](spin.gif)", workspace)

    assert [image.mime for image in found.images] == ["image/gif"], found.problems
    assert base64.b64decode(found.images[0].data) == gif


def test_an_svg_carrying_its_own_animation_rides_through_byte_for_byte(workspace: Path) -> None:
    """A prolog'd .svg with CSS and SMIL motion inside it is still just an SVG to the sniffer.

    Same testimony, second spelling: the motion lives in the file's own text — a
    ``<style>`` block and an ``<animate>`` element — where the sandboxed ``<img>`` runs
    styling and animation but not script, so the answer moves without ever executing the
    file's code. The XML prolog rides along because the sniff strips it, and the bytes
    come back identical.
    """
    svg = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
        b"<style>@keyframes widen { to { width: 10px } }</style>"
        b'<rect width="1" height="10">'
        b'<animate attributeName="width" from="1" to="10" dur="1s" repeatCount="indefinite"/>'
        b"</rect></svg>"
    )
    (workspace / "spin.svg").write_bytes(svg)

    found = answer_pictures("![spin](spin.svg)", workspace)

    assert [image.mime for image in found.images] == ["image/svg+xml"], found.problems
    assert base64.b64decode(found.images[0].data) == svg


# ---------------------------------------------------------------------- what is refused, and how


def test_a_reference_outside_the_working_directory_is_refused_without_its_directory(
    workspace: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "notes.png"
    outside.write_bytes(_png())

    found = answer_pictures(f"![a]({outside.as_posix()})", workspace)

    assert found.images == ()
    assert len(found.problems) == 1
    # The name is the half the person needs; the directory is the half this window was never given.
    assert "notes.png" in found.problems[0]
    assert str(tmp_path.resolve()) not in found.problems[0]
    assert "outside" in found.problems[0]


def test_dot_dot_cannot_climb_out_of_the_working_directory(workspace: Path, tmp_path: Path) -> None:
    outside = tmp_path / "secret.png"
    outside.write_bytes(_png())

    found = answer_pictures("![a](../secret.png)", workspace)

    assert found.images == ()
    assert "outside" in found.problems[0]


def test_a_symlink_out_of_the_working_directory_is_refused(workspace: Path, tmp_path: Path) -> None:
    outside = tmp_path / "secret.png"
    outside.write_bytes(_png())
    link = workspace / "link.png"
    try:
        link.symlink_to(outside)
    except OSError:  # pragma: no cover - Windows needs a privilege for symlinks
        pytest.skip("this machine will not let the test make a symlink")

    found = answer_pictures("![a](link.png)", workspace)

    assert found.images == ()
    assert "outside" in found.problems[0]


def test_a_file_url_naming_another_machine_is_refused(workspace: Path) -> None:
    found = answer_pictures("![a](file://other-host/share/chart.png)", workspace)

    assert found.images == ()
    assert "another machine" in found.problems[0]


@pytest.mark.skipif(not Path("C:/").exists(), reason="a drive letter is a Windows shape")
def test_a_file_url_that_writes_the_drive_where_a_host_would_go_is_a_local_file(
    workspace: Path,
) -> None:
    """``file://D:/charts/a.png`` names this machine, not another one.

    A Windows model writing a local path as a URL writes it with two slashes, and the parser then
    puts the drive letter in the *authority* — measured on this build's Python 3.13, where
    ``file://C:/x/y.png`` comes back with ``netloc='C:'``. Reading that as a host was measured too:
    the answer was told "another machine's files" about a file sitting in the working directory, and
    the drive branch of this module was unreachable for the spelling the module's own docstring
    promises. Both spellings have to land on the same file.
    """
    (workspace / "chart.png").write_bytes(_png())
    posix = (workspace / "chart.png").as_posix()

    as_a_model_writes_it = answer_pictures(f"![a](file://{posix})", workspace)
    as_a_browser_writes_it = answer_pictures(f"![a](file:///{posix})", workspace)

    assert [image.mime for image in as_a_model_writes_it.images] == ["image/png"], (
        as_a_model_writes_it.problems
    )
    assert as_a_model_writes_it.problems == ()
    assert as_a_model_writes_it.images == as_a_browser_writes_it.images, "one file, two spellings"


@pytest.mark.parametrize("reference", ["file://[", "http://["])
def test_a_reference_the_url_parser_cannot_read_is_a_sentence_and_not_a_crash(
    workspace: Path, reference: str
) -> None:
    """A stray bracket in model text is a thing that happens, and it used to take the turn with it.

    ``urlsplit`` answers "Invalid IPv6 URL" for a malformed authority — measured on this build's
    Python 3.13 — and that raise travelled out of this module into the code that ends the turn,
    which had already marked the turn ended: the terminal frame never went out, and the retry path
    recorded the assistant's row a second time. A reference nobody can parse is refused in words,
    like every other refusal here.
    """
    found = answer_pictures(f"![a]({reference})", workspace)

    assert found.images == ()
    assert found.problems == (
        "the answer's reference is not something this app can read, so nothing was opened",
    )


@pytest.mark.parametrize(
    ("reference", "phrase"),
    [
        ("https://example.com/chart.png", "network"),
        ("http://example.com/chart.png", "network"),
        ("ftp://example.com/chart.png", "network"),
        ("data:image/png;base64,AAAA", "inside the text"),
        ("smb://share/chart.png", "unknown kind"),
    ],
)
def test_a_reference_that_is_not_a_local_file_says_which_it_was(
    workspace: Path, reference: str, phrase: str
) -> None:
    found = answer_pictures(f"![a]({reference})", workspace)

    assert found.images == ()
    assert phrase in found.problems[0]


def test_a_reference_to_a_file_that_was_never_written_says_so(workspace: Path) -> None:
    found = answer_pictures("![a](chart.png)", workspace)

    assert found.images == ()
    assert found.problems == ("the answer points at `chart.png`, which is not there",)


def test_a_reference_to_the_directory_itself_is_not_a_picture(workspace: Path) -> None:
    found = answer_pictures("![a](.)", workspace)

    assert found.images == ()
    assert "not there" in found.problems[0]


def test_the_type_comes_from_the_bytes_and_not_from_the_suffix(workspace: Path) -> None:
    (workspace / "chart.png").write_text("<html><script>alert(1)</script></html>", encoding="utf-8")

    found = answer_pictures("![a](chart.png)", workspace)

    assert found.images == ()
    assert found.problems == ("`chart.png` is not a picture this app paints",)


def test_a_picture_past_the_ceiling_is_refused_with_its_own_size(workspace: Path) -> None:
    (workspace / "big.png").write_bytes(_png() + b"\x00" * MAX_ANSWER_IMAGE_BYTES)

    found = answer_pictures("![a](big.png)", workspace)

    assert found.images == ()
    assert "MB" in found.problems[0]
    assert "one picture may be" in found.problems[0]


def test_the_answer_total_is_a_ceiling_and_names_what_it_left_out(workspace: Path) -> None:
    # Three pictures just under the per-picture ceiling: the first two fit under the total, the
    # third does not. The refusal has to say which one and why, or the person counts references on
    # screen and finds a number that does not match what they can see.
    each = MAX_ANSWER_IMAGE_TOTAL_BYTES // 2 - 1024
    for name in ("a.png", "b.png", "c.png"):
        (workspace / name).write_bytes(_png() + b"\x00" * each)

    found = answer_pictures("![a](a.png) ![b](b.png) ![c](c.png)", workspace)

    assert len(found.images) == 2
    assert len(found.problems) == 1
    assert "c.png" in found.problems[0]
    assert "together pass" in found.problems[0]


def test_more_than_the_allowed_number_of_pictures_keeps_the_first_ones(workspace: Path) -> None:
    tiny = _png()
    for index in range(MAX_ANSWER_IMAGES + 2):
        (workspace / f"c{index}.png").write_bytes(tiny)

    found = answer_pictures(
        " ".join(f"![x](c{index}.png)" for index in range(MAX_ANSWER_IMAGES + 2)),
        workspace,
    )

    assert len(found.images) == MAX_ANSWER_IMAGES
    assert len(found.problems) == 2
    assert "4 pictures" in found.problems[0]


def test_the_sentences_about_refused_references_stop_at_the_declared_maximum(
    workspace: Path,
) -> None:
    """Every refusal sentence embeds a name the model wrote, and an answer may be 32 000 characters.

    Left alone, that list is a frame whose size the model chooses — and the field it travels in is
    declared ``max_length=16`` in ``events.py``, so a producer that wrote 24 sentences would be a
    payload the wire contract refuses, not a transcript with one line too many. The cap sits one
    below that maximum on purpose: a row whose pictures were dropped for the frame's own budget gets
    one more sentence appended on its way to the wire (``store/conversations.py``). And the sentence
    that replaces the rest says how many there were, because "there were more and they are not
    listed" is a fact the person can act on while silence is not.
    """
    missing = [f"gone{index}.png" for index in range(MAX_ANSWER_PROBLEMS + 8)]
    found = answer_pictures(" ".join(f"![x]({name})" for name in missing), workspace)

    assert found.images == ()
    assert len(found.problems) == MAX_ANSWER_PROBLEMS, (
        f"{len(found.problems)} sentences for a field that holds {MAX_ANSWER_PROBLEMS}"
    )
    assert found.problems[0] == f"the answer points at `{missing[0]}`, which is not there", (
        "the sentences that survive are the first ones, in the order the answer wrote them"
    )
    left_out = len(missing) - (MAX_ANSWER_PROBLEMS - 1)
    assert found.problems[-1] == (
        f"{left_out} more reference(s) in this answer are not described one by one"
    )


# --------------------------------------------------------------------------- nothing to look at


def test_an_answer_with_no_reference_sends_nothing_and_says_nothing(workspace: Path) -> None:
    assert (
        answer_pictures("the chart is in the working directory", workspace)
        == (answer_pictures("", workspace))
        == answer_pictures("![a](chart.png)", None)
    )


def test_a_reference_with_an_empty_target_is_a_problem_not_a_read(workspace: Path) -> None:
    found = answer_pictures("![a](file:///)", workspace)

    assert found.images == ()
    assert found.problems == ("the answer points at no file at all",)


def test_a_percent_encoded_nul_is_refused_and_opens_nothing(workspace: Path) -> None:
    # `unquote` turns `%00` back into a NUL. Measured on this machine's Python 3.13: `Path` keeps
    # it, `resolve()` hangs it off the current drive's root, and the containment check is what
    # refuses. The claim under test is the one that matters: nothing opened, nothing crashed.
    (workspace / "chart.png").write_bytes(_png())

    found = answer_pictures("![a](file:///%00chart.png)", workspace)

    assert found.images == ()
    assert found.problems == ("`chart.png` is outside the working directory, so it is not shown",)


def test_a_nul_inside_a_name_is_refused_as_a_missing_file(workspace: Path) -> None:
    # The other half of the same measurement: a NUL that stays inside the workspace reaches
    # `stat`, which answers "no" rather than raising. The name in the sentence has the NUL
    # stripped out of it, because a control character in a line the person reads moves the line.
    (workspace / "chart.png").write_bytes(_png())

    found = answer_pictures("![a](chart\x00.png)", workspace)

    assert found.images == ()
    assert found.problems == ("the answer points at `chart.png`, which is not there",)
    assert "\x00" not in found.problems[0]


# ------------------------------------------------------------------ the wiring this module offers


def test_the_hook_hands_the_same_root_to_every_call(workspace: Path) -> None:
    (workspace / "chart.png").write_bytes(_png())
    hook = answer_pictures_hook(workspace)

    assert len(hook("![a](chart.png)").images) == 1
    assert hook("no reference at all").images == ()


def test_the_ceilings_are_the_tool_picture_ceilings() -> None:
    # Not a coincidence and not a comment: `__main__.py` derives the socket's frame ceiling from the
    # tool numbers, so a larger budget for answer pictures would be a frame the transport refuses —
    # a refusal that arrives as a dropped connection instead of a sentence.
    assert MAX_ANSWER_IMAGE_BYTES == MAX_RESULT_IMAGE_BYTES
    assert MAX_ANSWER_IMAGES == MAX_RESULT_IMAGES
    assert MAX_ANSWER_IMAGE_TOTAL_BYTES == MAX_RESULT_IMAGE_TOTAL_BYTES
