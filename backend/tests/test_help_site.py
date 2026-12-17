"""The help site, checked against the code it documents.

``scripts/help-site.py`` generates ``help/settings.html`` from ``SettingsService.describe()`` and
then reads the hand-written pages back to measure them. That is a build step, and a build step
nobody runs is a build step that quietly stops being true: the reference would keep describing a
program that no longer exists, and it would read exactly as well as it did the day it was written.
So the same checks run here, on every ``pytest``.

They run against the folder **as it sits on disk**, not against a page generated in memory, because
the failure that matters is "the shipped folder is out of date" and only reading the folder can find
that. One test regenerates the page and compares it byte for byte, which is the check that catches a
setting added and no one re-running the generator.

What these tests do not claim: that the prose is correct. No program can tell whether a sentence
about what a button does is true. The pages were written from the components — ``StatusBar.tsx``,
``Composer.tsx``, ``SettingsPanel.tsx``, ``DreamPanel.tsx``, ``ApprovalCard.tsx`` — and the
components stay the source. What is measured here is the part that *is* measurable: that every page
is part of the site, every link lands on a page and on a place within it, every setting named in
prose exists, and every setting is described.
"""

from __future__ import annotations

import importlib.util
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from maximus import helppages
from maximus.config import AppConfig

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "help-site.py"
HELP_DIR = ROOT / "help"


def load_site() -> Any:
    """The generator, loaded by path. It is a script, so it has no importable name."""
    spec = importlib.util.spec_from_file_location("help_site", SCRIPT)
    assert spec is not None and spec.loader is not None, (
        f"the generator has to be where the docs say it is: {SCRIPT}"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pages_on_disk() -> dict[str, str]:
    """Every page in the help folder, exactly as a bundle would carry it."""
    pages = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(HELP_DIR.glob("*.html"))
    }
    assert pages, f"there are no HTML pages in {HELP_DIR}"
    return pages


@pytest.fixture(scope="module")
def rows() -> Iterator[list[dict[str, Any]]]:
    """Every setting, described by the service — asked once for the module.

    The generator loads its config out of a throwaway directory, so this is the shipped defaults and
    never this machine's keys or this machine's Whisper weights.
    """
    yield load_site().describe_rows()


# ------------------------------------------------------------------------ the folder is one site


def test_the_folder_holds_exactly_the_pages_the_navigation_promises() -> None:
    site = load_site()
    promised = {href for href, _ in site.NAV if href.endswith(".html")}
    present = set(pages_on_disk())
    assert promised == present, (
        "the bar every page carries and the folder on disk have drifted: "
        f"linked but absent {sorted(promised - present)}, present but unlinked "
        f"{sorted(present - promised)}"
    )


def test_every_page_loads_the_stylesheet_and_the_script() -> None:
    """The check that caught ten hand-written pages loading no script at all.

    A page that survives without ``help.js`` is the kind of defect nobody notices: the navigation
    stops marking where you are and the settings filter stops filtering, and nothing on the page
    says so.
    """
    problems = load_site().check_assets(pages_on_disk())
    assert problems == [], problems


def test_the_application_finds_this_folder_itself() -> None:
    """The help button appears because the process located these files, so that has to be measured.

    ``helppages.help_roots()`` answers from ``__file__`` in a development tree and from the
    executable in a bundle. Getting the development half wrong means a button that never appears
    while every page is present and correct.
    """
    found = helppages.help_dir()
    assert found is not None, "the application cannot find the help folder in the repository"
    assert found.resolve() == HELP_DIR.resolve(), f"found {found}, expected {HELP_DIR}"
    assert helppages.INDEX_PAGE in helppages.pages()


# ---------------------------------------------------------------------------- the site is truthful


def test_every_internal_link_lands_somewhere() -> None:
    problems = load_site().check_links(pages_on_disk())
    assert problems == [], "a help page links to a page that is not in the folder"


def test_every_anchor_a_link_asks_for_is_on_the_page_that_receives_it() -> None:
    """The other half of "the link works": the page exists *and* the place on it does.

    A section and the link to it are usually written in the same sitting, and the link is the part
    that gets the name wrong. The reader lands on the right page, one screen above the answer, and
    nothing on that page says so.
    """
    problems = load_site().check_anchors(pages_on_disk())
    assert problems == [], problems


def test_the_anchor_check_bites_on_a_section_renamed_under_a_link() -> None:
    """A check that cannot fail says nothing. This is the shape it has to catch."""
    site = load_site()
    renamed = {
        "privacy.html": '<h2 id="attach">a file</h2>',
        "index.html": '<a href="privacy.html#attached">attached</a>',
    }
    assert site.check_anchors(renamed) != [], "a dangling cross-page anchor went through"
    same_page = {"a.html": '<a href="#here">here</a><h2 id="here">x</h2>'}
    assert site.check_anchors(same_page) == [], "a same-page anchor that exists was reported"
    # A missing page is `check_links`' problem, not this one — reporting it twice would be two
    # sentences for one defect.
    assert site.check_anchors({"a.html": '<a href="gone.html#x">x</a>'}) == []


def test_every_setting_named_in_prose_is_a_setting_this_build_has(
    rows: list[dict[str, Any]],
) -> None:
    """A page that tells someone to set ``voice.wake_word`` has to be able to name it."""
    site = load_site()
    known = {str(row["path"]) for row in rows}
    problems = site.check_paths(pages_on_disk(), known)
    assert problems == [], problems


def test_the_reference_describes_every_setting_the_panel_offers(rows: list[dict[str, Any]]) -> None:
    """The "don't forget any" of the settings reference, measured rather than promised."""
    page = pages_on_disk()[load_site().GENERATED_PAGE]
    problems = load_site().check_covered(rows, page)
    assert problems == [], (
        "a setting exists in the panel and not in the reference — re-run "
        "`uv run --project backend python scripts/help-site.py`"
    )


def test_the_reference_on_disk_is_the_generated_one(rows: list[dict[str, Any]]) -> None:
    """Byte for byte. A setting changed in code and the page not regenerated fails here.

    This is the test that makes the generated page safe to commit: it can only be current if someone
    ran the generator after the last change to a setting.
    """
    site = load_site()
    fresh = site.render_page(rows, AppConfig.model_json_schema())
    on_disk = pages_on_disk()[site.GENERATED_PAGE]
    assert fresh == on_disk, (
        "help/settings.html is not what the current code generates — re-run "
        "`uv run --project backend python scripts/help-site.py` and commit the result"
    )


def test_every_setting_has_a_sentence_written_for_it(rows: list[dict[str, Any]]) -> None:
    """One sentence per setting, shared by the info bubble in the window and the reference page."""
    without = [str(row["path"]) for row in rows if not row.get("help")]
    assert without == [], f"settings_help.HELP has no sentence for: {', '.join(without)}"


def test_the_reference_prints_no_machine_answer(rows: list[dict[str, Any]]) -> None:
    """The page is generated on the build machine and read on someone else's.

    Two answers move between machines — the data directory, and which Whisper weights are on the
    disk — and both have to be replaced by the rule rather than printed as measured. A stranger's
    path on a stranger's screen is a documentation bug nobody catches, because on the machine that
    generated the page it is perfectly correct.
    """
    site = load_site()
    page = pages_on_disk()[site.GENERATED_PAGE]
    for row in rows:
        if not row["secret"]:
            continue
        value = row.get("value")
        assert not (isinstance(value, str) and value and value in page), (
            f"{row['path']} printed its value into the help site"
        )
    assert "%LOCALAPPDATA%\\Maximus" in page, "the data directory should be stated as the rule"

    # Only the option notes can answer about the wrong machine. Prose is allowed to say "this
    # machine", because the person reading it is standing at theirs; a note is a value the generator
    # measured on its own disk and pasted into a page that travels.
    states = ("on this machine", "not downloaded (", "this build has no Whisper")
    for block in re.findall(r'<ul class="options">(.*?)</ul>', page, re.S):
        for state in states:
            assert state not in block, (
                f"an option list says {state!r}, which is an answer about whoever generated the "
                "page — the Whisper sizes have to be printed from KNOWN_MODELS instead"
            )
    sizes = site.STATIC_NOTES.get("voice.whisper_model", {})
    assert sizes, "the Whisper sizes need static notes — the panel's describe this machine"
    listed = [b for b in re.findall(r'<ul class="options">(.*?)</ul>', page, re.S) if ">tiny<" in b]
    assert listed, "the reference does not list the Whisper sizes at all"
    for name, size in sizes.items():
        assert f"<code>{name}</code> — {size}" in listed[0], (
            f"{name} is listed without the weight a person is deciding about ({size})"
        )
