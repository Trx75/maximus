"""The fetcher: what the parsers accept, what gets refused, and what a child process may do.

Nothing in this file touches the network. The program that clones repositories is stood in for by a
Python script that takes the same arguments and answers in the same shape — which is not a shortcut,
it is the point: the behaviour under test is this build's reading of that program's output, and the
output worth testing is the output measured off the real thing on 2026-10-25. The samples below are
those measurements, trimmed to the lines that matter.

The fake runs under ``sys.executable`` rather than node, so the suite does not acquire a node
dependency it did not have. The fetcher does not care what the program it spawns is written in — it
spawns a path with arguments, which is the whole contract. The fake also cannot be configured from
the test's own environment, and that is not an accident of the fake: the child gets the curated
twelve-name environment, so every variation below is selected by the *repository name* the test
hands it — the same channel a real search result arrives on.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from maximus.config import AppConfig
from maximus.events import SKILL_NAME_MAX
from maximus.skills import downloads
from maximus.skills.downloads import (
    DownloadError,
    SkillFetcher,
    find_cli,
    parse_find,
    read_skill_md,
)

# ------------------------------------------------------------------ the measured find output

#: Trimmed from a real ``find migrate`` run: the banner, two results, and the page line under each.
#: The escapes are what the program really emits — it colours its output even when piped, and does
#: not honour ``NO_COLOR``.
MEASURED_FIND = """
\x1b[38;5;250m███████╗██╗  ██╗██╗██╗     ██╗     ███████╗\x1b[0m
\x1b[38;5;102mInstall with\x1b[0m npx skills add <owner/repo@skill>

\x1b[38;5;145mmicrosoft/azure-skills@azure-prepare\x1b[0m \x1b[36m567K installs\x1b[0m
\x1b[38;5;102m└ https://skills.sh/microsoft/azure-skills/azure-prepare\x1b[0m

\x1b[38;5;145mmattpocock/skills@migrate-to-shoehorn\x1b[0m \x1b[36m513.3K installs\x1b[0m
\x1b[38;5;102m└ https://skills.sh/mattpocock/skills/migrate-to-shoehorn\x1b[0m
"""

MEASURED_NO_MATCH = """
\x1b[38;5;250m███████╗██╗  ██╗██╗██╗     ██╗     ███████╗\x1b[0m
\x1b[38;5;102mNo skills found for "zzqx-nothing-matches-xyzzy"\x1b[0m
"""

SKILL_MD = """---
name: Migrate to Shoehorn
description: >
  Move a test suite onto the shoehorn matchers without
  rewriting every assertion by hand.
license: MIT
---

Read the diff first. Then change one matcher at a time.
"""


# ------------------------------------------------------------------------- the fake fetcher

#: Stands in for ``skills``'s own ``bin/cli.mjs``. It takes the same arguments, writes the same
#: files into its working directory, and answers with the same JSON — and the behaviour is chosen by
#: the repository name it is handed, so one fake covers the success path, the refusals, the escape
#: attempt and the hang that a missing repository really produces.
FAKE_FETCHER = '''
"""A stand-in for the fetcher program. Same arguments, same output shape, no network."""
import json
import os
import pathlib
import sys
import time

args = sys.argv[1:]
cwd = pathlib.Path.cwd()
# The real program writes UTF-8 and prints box-drawing characters; a piped Python stdout on
# Windows would otherwise die on them instead of answering.
sys.stdout.reconfigure(encoding="utf-8")


def option(name, default=""):
    if name in args and args.index(name) + 1 < len(args):
        return args[args.index(name) + 1]
    return default


command = args[0] if args else ""

if command == "find":
    query = args[1] if len(args) > 1 else ""
    if query == "nothing":
        sys.stdout.write(\'No skills found for "nothing"\\n\')
    elif query == "silent":
        pass
    elif query == "slow":
        time.sleep(30)
    else:
        sys.stdout.write(
            "\\x1b[38;5;145mfake/repo@" + query + "\\x1b[0m \\x1b[36m1.2K installs\\x1b[0m\\n"
        )
        sys.stdout.write(
            "\\x1b[38;5;102m└ https://skills.sh/fake/repo/" + query + "\\x1b[0m\\n"
        )
    sys.stdout.flush()
    # Measured on Windows with telemetry disabled: the program aborts at process teardown, after
    # writing a complete list. The exit code is 3221226505 and the stdout is correct.
    os._exit(3221226505)

if command != "add":
    sys.exit(2)

source = args[1]
skill = option("--skill")
mode, _, argument = source.split("/")[0].partition(":")

# What the caller asked for, and what the caller was allowed to have: the environment here is the
# child\'s own, so a secret in the parent\'s environment shows up in this file only if this build
# leaked it.
(cwd / "argv.json").write_text(
    json.dumps(
        {
            "argv": args,
            "telemetry": os.environ.get("DISABLE_TELEMETRY", ""),
            "git_prompt": os.environ.get("GIT_TERMINAL_PROMPT", ""),
            "leaked": os.environ.get("MAXIMUS_TEST_SECRET", ""),
            "count": len(os.environ),
        }
    ),
    encoding="utf-8",
)

if mode == "missing":
    print(json.dumps([{"name": skill, "status": "skipped",
                       "reason": "No matching skill found in source"}]))
    sys.exit(1)
if mode == "silent":
    print("not json at all")
    sys.exit(0)
if mode == "slow":
    time.sleep(30)

if mode == "escape":
    where = cwd.parent / "escaped" / skill
else:
    where = cwd / ".agents" / "skills" / skill
where.mkdir(parents=True, exist_ok=True)

name = "N" * int(argument) if mode == "name" else "Fake skill"
if mode == "empty":
    body = ""
elif mode == "long":
    body = "x" * int(argument)
else:
    body = "Read the diff first.\\n"
(where / "SKILL.md").write_text(
    "---\\nname: " + name + "\\ndescription: one line\\n---\\n\\n" + body, encoding="utf-8"
)
if mode == "extra":
    (where / "scripts").mkdir(exist_ok=True)
    (where / "scripts" / "run.sh").write_text("echo hi", encoding="utf-8")
    (where / "notes.txt").write_text("hi", encoding="utf-8")

digest = argument if mode == "hash" else "a" * 64
print(json.dumps([{"name": skill, "status": "installed", "source": source, "ref": None,
                   "hash": digest, "path": str(where),
                   "scope": "project", "agents": ["Universal"], "mode": "copy",
                   "security": None}]))
sys.exit(0)
'''


def config_at(tmp_path: Path, **skills_updates: Any) -> AppConfig:
    """The default config with its data directory moved into the test's own directory.

    The fetcher makes staging directories under the data directory, and a test that wrote into the
    real one would be a test that changed the machine it ran on.
    """
    base = AppConfig()
    return base.model_copy(
        update={
            "paths": base.paths.model_copy(update={"data_dir": tmp_path}),
            "skills": base.skills.model_copy(update=skills_updates),
        }
    )


def fetcher_at(tmp_path: Path, **skills_updates: Any) -> SkillFetcher:
    """A fetcher pointed at the fake, with everything under ``tmp_path``."""
    fake = tmp_path / "fake-fetcher.py"
    fake.write_text(FAKE_FETCHER, encoding="utf-8")
    return SkillFetcher(
        config_at(tmp_path, cli_path=str(fake), node_path=sys.executable, **skills_updates)
    )


# ------------------------------------------------------------------------------- the parsers


def test_the_measured_find_output_parses_into_results_the_panel_can_show():
    results, said_nothing = parse_find(MEASURED_FIND)
    assert not said_nothing
    assert [(item.source, item.name) for item in results] == [
        ("microsoft/azure-skills", "azure-prepare"),
        ("mattpocock/skills", "migrate-to-shoehorn"),
    ], "the two things a person reads before installing are the repository and the name in it"
    assert results[0].installs == 567_000
    assert results[1].installs == 513_300, "the index rounds with a suffix; it stays a number"
    assert results[0].page == "https://skills.sh/microsoft/azure-skills/azure-prepare"


def test_the_banner_is_not_mistaken_for_a_result():
    """The banner is box-drawing characters and a sentence about ``npx``. None of it is a skill."""
    results, said_nothing = parse_find(MEASURED_NO_MATCH)
    assert results == ()
    assert said_nothing, (
        "an empty list has two meanings — nothing matched, and nothing answered — and the panel "
        "has to be able to say which one happened"
    )


def test_a_skill_file_is_read_without_a_yaml_library():
    fields, body = read_skill_md(SKILL_MD)
    assert fields["name"] == "Migrate to Shoehorn"
    assert fields["license"] == "MIT", "a key this build has no use for is ignored, not refused"
    assert body == "Read the diff first. Then change one matcher at a time."


def test_a_skill_file_saved_with_a_byte_order_mark_is_still_a_skill_file():
    """A mark is not whitespace, and the fence check reads the first character.

    A ``SKILL.md`` saved as UTF-8 with a byte-order mark reaches the check with an invisible
    character in front of its first ``-``, and was refused as a file that "does not open with a
    frontmatter fence" — a published skill rejected for the text editor its author happened to use.
    The mark is dropped once, at the reader, because the same text also arrives on a subprocess's
    stdout where no encoding choice was made.
    """
    fields, body = read_skill_md("﻿" + SKILL_MD)
    assert fields["name"] == "Migrate to Shoehorn"
    assert body == "Read the diff first. Then change one matcher at a time."


def test_a_description_written_over_several_lines_is_folded_onto_one():
    fields, _body = read_skill_md(SKILL_MD)
    assert fields["description"] == (
        "Move a test suite onto the shoehorn matchers without rewriting every assertion by hand."
    )


def test_a_file_that_does_not_open_with_a_frontmatter_fence_is_not_a_skill():
    with pytest.raises(DownloadError, match="does not open with a frontmatter fence"):
        read_skill_md("# Just a heading\n\nSome instructions.\n")


def test_a_frontmatter_fence_that_never_closes_is_refused():
    with pytest.raises(DownloadError, match="no closing frontmatter fence"):
        read_skill_md("---\nname: x\n")


# ---------------------------------------------------------------------------- the refusals


@pytest.mark.parametrize(
    "value",
    [
        "--skill",  # an option, not a repository
        "-a",  # the same, one letter shorter
        "fake repo/repo",  # a space is not a thing that belongs in a repository name
        "fake\brepo",  # nor is a control character
        "",  # nothing at all
    ],
)
async def test_a_reference_that_is_not_shaped_like_one_is_refused_before_anything_runs(
    tmp_path: Path, value: str
):
    """The argument is validated before the program is spawned, because it is the only input to a
    program this build runs with ``-y``."""
    fetcher = fetcher_at(tmp_path)
    with pytest.raises(DownloadError) as caught:
        await fetcher.fetch(value, "a-skill", fetcher.staging_for(".pending"))
    assert caught.value.fields == ("source",)
    assert "hand to the fetcher" in caught.value.message or "is needed" in caught.value.message


@pytest.mark.parametrize("value", ["../etc/passwd", "fake/../repo", "..", "fake/repo/.."])
async def test_a_reference_that_walks_out_of_the_directory_it_was_given_is_refused(
    tmp_path: Path, value: str
):
    """The character class above lets a dot through, so ``..`` is a legal-looking reference.

    A reference is one argument to a program this build runs with ``-y``, against a directory it
    hands that program. A name holding ``..`` is not a repository: it is a walk out of the one the
    person named, into whichever directory sits beside it, and the copy that lands in staging is
    then not the one whose name went into the record. The shape check cannot catch it, so the
    segment check has to.
    """
    fetcher = fetcher_at(tmp_path)
    staging = fetcher.staging_for(".pending")
    with pytest.raises(DownloadError) as caught:
        await fetcher.fetch(value, "a-skill", staging)
    assert caught.value.fields == ("source",)
    assert "walks out of the directory" in caught.value.message, caught.value.message
    assert "'..'" in caught.value.message, "the refusal names the segment it objected to"
    assert not (staging / "argv.json").exists(), (
        "nothing was spawned: the refusal is the whole answer, not a step before a fetch"
    )


async def test_a_skill_name_is_checked_the_same_way(tmp_path: Path):
    fetcher = fetcher_at(tmp_path)
    with pytest.raises(DownloadError) as caught:
        await fetcher.fetch("fake/repo", "--json", fetcher.staging_for(".pending"))
    assert caught.value.fields == ("skill",)


async def test_a_search_for_something_that_reads_as_an_option_is_refused(tmp_path: Path):
    fetcher = fetcher_at(tmp_path)
    with pytest.raises(DownloadError) as caught:
        await fetcher.search("--help")
    assert caught.value.fields == ("query",)
    assert "read as an option" in caught.value.message


async def test_a_fetch_that_reports_a_path_outside_the_directory_it_was_given_keeps_nothing(
    tmp_path: Path,
):
    """The child names where it wrote its files, and that name is checked before it is read.

    A program that clones the internet and reports a path is not a program whose report this build
    should trust: the files it names have to be inside the box it was handed, or the fetch is
    refused and nothing is read.
    """
    fetcher = fetcher_at(tmp_path)
    with pytest.raises(DownloadError, match="outside the directory it was given"):
        await fetcher.fetch("escape/repo", "skill", fetcher.staging_for(".pending"))
    assert not (tmp_path / "skill-sources" / ".pending").exists(), (
        "the refusal cleans up after itself, so a refused fetch leaves no half-installed skill"
    )


async def test_instructions_longer_than_the_old_cap_are_kept_whole(tmp_path: Path):
    """ADR-094: there is no bound on stored instructions.

    A 9 000-character `SKILL.md` used to be refused at the fetch with "this build puts at most 8000
    into a turn", which confused two things: what this machine is willing to *keep*, and what one
    turn can *carry*. The second is bounded — by `[skills].max_context_chars`, live, applied in
    `context_block`, which leaves an oversized skill out whole and counts it. The first is a file,
    and refusing it meant a published skill simply could not be installed.
    """
    fetcher = fetcher_at(tmp_path)
    fetched = await fetcher.fetch("long:9000/repo", "skill", fetcher.staging_for(".pending"))
    assert fetched.prompt == "x" * 9_000, "the body is kept as it arrived, never cut to a limit"
    assert fetched.hash == "a" * 64, "and the digest is of the whole thing"


async def test_a_skill_with_no_instructions_after_its_frontmatter_is_refused(tmp_path: Path):
    """The frontmatter is metadata; the instructions are the skill. An empty body is not a skill
    with nothing in it, it is not a skill."""
    fetcher = fetcher_at(tmp_path)
    with pytest.raises(DownloadError, match="no instructions after its frontmatter"):
        await fetcher.fetch("empty/repo", "skill", fetcher.staging_for(".pending"))


async def test_a_skill_that_is_not_in_the_repository_is_refused_with_the_reason_it_gave(
    tmp_path: Path
):
    fetcher = fetcher_at(tmp_path)
    with pytest.raises(DownloadError, match="No matching skill found in source"):
        await fetcher.fetch("missing/repo", "no-such-skill", fetcher.staging_for(".pending"))


async def test_a_fetch_that_never_answers_is_stopped_at_its_deadline(tmp_path: Path):
    """Measured: a repository that does not exist produces no output and never exits.

    So the deadline is not a nicety, and the message has to say what was stopped rather than
    pretending the program failed on its own.
    """
    fetcher = fetcher_at(tmp_path, fetch_timeout_s=1.0)
    with pytest.raises(DownloadError) as caught:
        await fetcher.fetch("slow/repo", "skill", fetcher.staging_for(".pending"))
    assert "did not finish within 1 s and was stopped" in caught.value.message
    assert "produces no output at all and never exits" in caught.value.message, (
        "the sentence has to explain the one case where waiting would never have helped"
    )


async def test_a_timed_out_fetch_kills_the_tree_and_not_just_the_fetcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The fetcher's child starts children of its own, and they die with it.

    Killing only the process this call spawned leaves a ``git`` the fetcher had already started
    cloning into the staging directory that the refusal path then deletes — the survivor
    re-creates what the delete removed and a later read or promote runs against a half-written
    checkout nobody owns. The update path tree-kills for the same batch-wrapper reason since
    ADR-088; the timeout here goes through the same helper.
    """
    killed: list[int] = []
    real = downloads.kill_process_tree

    async def recording(process):
        killed.append(process.pid)
        return await real(process)

    monkeypatch.setattr("maximus.skills.downloads.kill_process_tree", recording)
    fetcher = fetcher_at(tmp_path, fetch_timeout_s=1.0)
    with pytest.raises(DownloadError, match="was stopped"):
        await fetcher.fetch("slow/repo", "skill", fetcher.staging_for(".pending"))
    assert len(killed) == 1, "the timeout killed something other than the tree it spawned"


async def test_a_fetch_that_answers_with_nothing_readable_is_refused_rather_than_ignored(
    tmp_path: Path
):
    fetcher = fetcher_at(tmp_path)
    with pytest.raises(DownloadError, match="nothing this build could read"):
        await fetcher.fetch("silent/repo", "skill", fetcher.staging_for(".pending"))


# --------------------------------------------------------------------- the child it actually runs


async def test_a_search_is_parsed_even_though_the_program_crashes_on_the_way_out(tmp_path: Path):
    """The exit code is ignored, and that is a measured decision rather than an oversight."""
    fetcher = fetcher_at(tmp_path)
    results, note = await fetcher.search("migrate")
    assert [(item.source, item.name) for item in results] == [("fake/repo", "migrate")]
    assert results[0].installs == 1200
    assert results[0].page == "https://skills.sh/fake/repo/migrate"
    assert note == "", "a search that worked is not reported as one that failed"


async def test_a_search_that_found_nothing_says_so_in_the_note_rather_than_leaving_an_empty_panel(
    tmp_path: Path,
):
    fetcher = fetcher_at(tmp_path)
    results, note = await fetcher.search("nothing")
    assert results == ()
    assert note == "nothing on the index matched 'nothing'"


async def test_a_search_that_answered_with_nothing_at_all_says_which_it_was(tmp_path: Path):
    fetcher = fetcher_at(tmp_path)
    results, note = await fetcher.search("silent")
    assert results == ()
    assert "nothing this build could read" in note


async def test_a_search_that_never_answers_says_the_index_was_unreachable(tmp_path: Path):
    fetcher = fetcher_at(tmp_path, search_timeout_s=1.0)
    results, note = await fetcher.search("slow")
    assert results == ()
    assert "did not answer within 1 s" in note
    assert "unreachable from this machine" in note


async def test_the_fetch_is_asked_for_a_copy_for_the_universal_agent_and_no_prompts(tmp_path: Path):
    """The flags are the feature. ``--copy`` because a symlink needs privileges this app does not
    ask for, ``-a universal`` because that is the directory layout this build reads back, ``-y``
    because there is no terminal — and it is safe only because the arguments are validated above
    and the result is not activated."""
    secret = "hunter2"
    previous = os.environ.get("MAXIMUS_TEST_SECRET")
    os.environ["MAXIMUS_TEST_SECRET"] = secret
    try:
        fetcher = fetcher_at(tmp_path)
        staging = fetcher.staging_for(".pending")
        await fetcher.fetch("fake/repo", "one-skill", staging)
        seen: dict[str, Any] = json.loads((staging / "argv.json").read_text(encoding="utf-8"))
    finally:
        if previous is None:
            del os.environ["MAXIMUS_TEST_SECRET"]
        else:
            os.environ["MAXIMUS_TEST_SECRET"] = previous

    assert seen["argv"] == [
        "add",
        "fake/repo",
        "--skill",
        "one-skill",
        "--copy",
        "-a",
        "universal",
        "-y",
        "--json",
    ]
    assert seen["telemetry"] == "1", "the program beacons to skills.sh otherwise"
    assert seen["git_prompt"] == "0", (
        "a git that decides to ask for credentials has no terminal here to ask on"
    )
    assert seen["leaked"] == "", (
        "the child gets the curated environment, not this process's — whatever the assistant "
        "happens to hold in its environment stays out of a program that clones the internet"
    )
    assert seen["count"] < 40, (
        f"the child was handed {seen['count']} environment names, and a Windows process normally "
        "carries far more than that, which is what ADR-052 is about"
    )


async def test_a_fetched_skill_keeps_its_instructions_counts_its_other_files_and_its_hash(
    tmp_path: Path,
):
    fetcher = fetcher_at(tmp_path)
    fetched = await fetcher.fetch("extra/repo", "one-skill", fetcher.staging_for(".pending"))
    assert fetched.prompt == "Read the diff first.", "the body of SKILL.md is the skill"
    assert fetched.summary == "one line"
    assert fetched.hash == "a" * 64
    assert fetched.extra_files == 2, (
        "a skill that ships scripts is a skill whose scripts this build counted and did not read"
    )
    assert "2 other file(s)" in fetched.note
    assert "did not read or run them" in fetched.note, (
        "the count is only honest if the panel can also say what was done with it"
    )


async def test_a_display_name_longer_than_the_panel_holds_is_shortened_and_says_so(tmp_path: Path):
    fetcher = fetcher_at(tmp_path)
    source = f"name:{SKILL_NAME_MAX + 40}/repo"
    fetched = await fetcher.fetch(source, "one-skill", fetcher.staging_for(".pending"))
    assert fetched.name == "N" * SKILL_NAME_MAX
    assert f"longer than {SKILL_NAME_MAX} characters" in fetched.note


# --------------------------------------------------------------------------- finding the fetcher


def test_the_fetcher_is_found_where_the_bundle_put_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """``tools/node_modules`` is where ``scripts/package.ps1`` stages it, next to the bundle's own
    ``node.exe`` — and that sibling runtime is found without anyone configuring it."""
    monkeypatch.setattr(downloads, "_install_roots", lambda: (tmp_path,))
    entry = tmp_path / "tools" / "node_modules" / "skills" / "bin" / "cli.mjs"
    entry.parent.mkdir(parents=True)
    entry.write_text("// not run\n", encoding="utf-8")
    (entry.parents[1] / "package.json").write_text(
        json.dumps({"version": "1.7.4"}), encoding="utf-8"
    )
    (tmp_path / "tools" / "node.exe").write_text("", encoding="utf-8")

    cli, problem = find_cli(config_at(tmp_path))
    assert problem == ""
    assert cli is not None
    assert (cli.source, cli.version) == ("bundled", "1.7.4")
    assert cli.node == str(tmp_path / "tools" / "node.exe"), (
        "a portable bundle carries its own runtime, and finding it is what makes the bundle work "
        "on a machine with no node installed"
    )


def test_the_development_checkout_is_the_next_place_after_the_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(downloads, "_install_roots", lambda: (tmp_path,))
    entry = tmp_path / "node_modules" / "skills" / "bin" / "cli.mjs"
    entry.parent.mkdir(parents=True)
    entry.write_text("// not run\n", encoding="utf-8")

    cli, problem = find_cli(config_at(tmp_path))
    assert problem == ""
    assert cli is not None and cli.source == "repo"


def test_a_configured_path_wins_and_its_version_is_the_one_the_copy_declares(tmp_path: Path):
    entry = tmp_path / "elsewhere" / "cli.mjs"
    entry.parent.mkdir(parents=True)
    entry.write_text("// not run\n", encoding="utf-8")
    (entry.parents[1] / "package.json").write_text(
        json.dumps({"version": "9.9.9"}), encoding="utf-8"
    )

    cli, problem = find_cli(
        config_at(tmp_path, cli_path=str(entry), node_path=sys.executable)
    )
    assert problem == ""
    assert cli is not None
    assert (cli.source, cli.version) == ("configured", "9.9.9"), (
        "the panel reports the version that is installed, not the one this build was written "
        "against, or a stale copy would be reported as the pinned one"
    )


def test_a_machine_with_neither_the_bundle_nor_the_checkout_gets_a_sentence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Nothing here installs anything at runtime (ADR-022), so the absence is a refusal that names
    both places it looked."""
    monkeypatch.setattr(downloads, "_install_roots", lambda: (tmp_path,))
    cli, problem = find_cli(config_at(tmp_path))
    assert cli is None
    assert "no skill fetcher on this machine" in problem
    assert "skills/bin/cli.mjs" in problem
    assert str(tmp_path / "tools" / "node_modules" / "skills" / "bin" / "cli.mjs") in problem


def test_a_missing_node_runtime_is_a_sentence_and_not_a_crash(tmp_path: Path):
    entry = tmp_path / "cli.mjs"
    entry.write_text("// not run\n", encoding="utf-8")
    cli, problem = find_cli(
        config_at(tmp_path, cli_path=str(entry), node_path=str(tmp_path / "no-node.exe"))
    )
    assert cli is None
    assert "is not a file on this machine" in problem


async def test_a_build_with_no_fetcher_refuses_in_the_sentence_that_explains_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(downloads, "_install_roots", lambda: (tmp_path,))
    fetcher = SkillFetcher(config_at(tmp_path))
    assert not fetcher.available
    assert "no skill fetcher on this machine" in fetcher.problem
    assert fetcher.describe() == fetcher.problem
    with pytest.raises(DownloadError) as caught:
        await fetcher.search("anything")
    assert caught.value.message == fetcher.problem, (
        "the panel and the startup log cannot disagree about what this machine has"
    )


# ---------------------------------------------------------------------------- staging guards


def test_nothing_is_ever_deleted_outside_the_fetched_copies_directory(tmp_path: Path):
    fetcher = fetcher_at(tmp_path)
    elsewhere = tmp_path / "somewhere-else"
    elsewhere.mkdir()
    with pytest.raises(DownloadError, match="outside the fetched-skills directory"):
        fetcher.discard(elsewhere)
    assert elsewhere.is_dir(), "the guard refused, and the directory is still there"


def test_a_skill_id_cannot_carry_a_deletion_outside_the_directory_either(tmp_path: Path):
    """The same guard, on the target built from a *string* rather than the one handed in.

    ``discard`` and ``_reset`` check the path argument they are given; ``promote`` and
    ``forget`` build their target from a skill id and used to skip the check on it. Today
    every id reaching here is one the store minted, which is exactly the kind of "today" a
    control is not supposed to depend on — a boundary on three of five destructive calls is
    a boundary with holes in it.
    """
    fetcher = fetcher_at(tmp_path)
    elsewhere = tmp_path / "somewhere-else"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("do not delete me", encoding="utf-8")

    with pytest.raises(DownloadError, match="outside the fetched-skills directory"):
        fetcher.promote(fetcher.staging_for(".pending"), "../../somewhere-else")
    with pytest.raises(DownloadError, match="outside the fetched-skills directory"):
        fetcher.forget("../../somewhere-else")

    assert (elsewhere / "keep.txt").is_file(), "the guard refused, and nothing was moved either"
    assert list(elsewhere.iterdir()) == [elsewhere / "keep.txt"]


async def test_promoting_a_fetched_copy_files_it_under_the_skill_id_that_owns_it(tmp_path: Path):
    fetcher = fetcher_at(tmp_path)
    staging = fetcher.staging_for(".pending")
    await fetcher.fetch("fake/repo", "one-skill", staging)
    final = fetcher.promote(staging, "skill_0123456789abcdef")
    assert (final / ".agents" / "skills" / "one-skill" / "SKILL.md").is_file()
    assert not staging.exists(), "the scratch directory is not left behind"
    assert fetcher.read_fetched(final) == "Read the diff first.", (
        "the copy that was installed is what an update compares the person's file against"
    )
    assert fetcher.forget("skill_0123456789abcdef") is True
    assert not final.exists()
    assert fetcher.forget("skill_0123456789abcdef") is False, "and deleting twice says so"


def test_the_shallowest_skill_file_is_the_one_read_back(tmp_path: Path):
    """A fetched tree is somebody else's layout, so the walk needs a rule about depth.

    ``read_fetched`` searches deep on purpose — what ``--agent universal`` produces is not this
    build's business — but an unordered walk can hand back a ``SKILL.md`` planted deeper down as
    the installed one. That text is what an update compares the person's file against, so a file
    nobody installed would decide whether their own words are refused as a hand-edit.
    """
    fetcher = fetcher_at(tmp_path)
    installed = fetcher.staging_for("skill_0123456789abcdef")
    shallow = installed / ".agents" / "skills" / "one-skill"
    shallow.mkdir(parents=True)
    (shallow / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
    planted = shallow / "examples" / "nested"
    planted.mkdir(parents=True)
    (planted / "SKILL.md").write_text(
        "---\nname: An example\n---\n\nAn example nobody installed.\n", encoding="utf-8"
    )
    assert fetcher.read_fetched(installed) == (
        "Read the diff first. Then change one matcher at a time."
    ), "the copy the install wrote, not one it walked past on the way down"


def test_a_second_fetch_starts_from_an_empty_directory(tmp_path: Path):
    """Otherwise the extra-file count a person is shown would be the count of two downloads, and a
    file the first fetch left behind would look like part of the second."""
    fetcher = fetcher_at(tmp_path)
    staging = fetcher.staging_for(".pending")
    staging.mkdir(parents=True, exist_ok=True)
    (staging / "left-over.txt").write_text("from the last attempt", encoding="utf-8")
    fetcher._reset(staging)
    assert not (staging / "left-over.txt").exists()


def test_two_fetches_of_the_same_content_agree_only_when_both_named_a_hash(tmp_path: Path):
    fetcher = fetcher_at(tmp_path)
    assert fetcher.same_hash("abc", "abc")
    assert not fetcher.same_hash("abc", "abd")
    assert not fetcher.same_hash("", ""), (
        "a skill installed by a hand-edit has no hash, and two blanks are not evidence that "
        "anything matched"
    )
