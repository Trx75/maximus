"""The skill files: one ``<id>.json`` per skill, and what reading a directory of them guarantees.

The brief asked for skills "saved as files in a skills directory" that the person can manage from
the panel *and* from outside it. Every test here is about keeping that promise honest:

* **The file is the record.** A create writes a file named after the id it contains; a delete
  unlinks it; a hand-edit made while the app runs is what the next refresh reports. If the
  process's memory were the record, editing a file by hand would be a way to make the panel lie.
* **A file this build cannot read is named, not dropped.** An empty list because one file had a
  typo is the claim "you have no skills" about a directory that has a skill in it.
* **The name and the id inside have to agree.** Two files claiming one id means an edit by that id
  has no defined which.
* **The budget leaves skills out whole.** A prompt cut mid-sentence is a different instruction from
  the one the person switched on.

The store's clock is a parameter, so the stamps and the order these tests assert on are the ones
the test wrote.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from maximus.skills.store import SKILL_HEADER, SKILL_LIMIT, SkillError, SkillStore

#: Every key one skill file holds, pinned as a set. A key added to the model has to appear here,
#: which is the point: the file is the record, and a field that stopped being written would be a
#: field a hand-editor of the file could not see or fix.
SKILL_KEYS = {
    "id",
    "name",
    "prompt",
    "enabled",
    "created_at",
    "updated_at",
    "source",
    "conversation_id",
    "summary",
    # Provenance, added by ADR-093. Empty for a skill this person wrote, and the whole record of
    # where a downloaded one came from.
    "origin",
    "upstream",
    "hash",
    "extra_files",
}


class Clock:
    """The stamp the store writes, moved by the test.

    The list is ordered by ``created_at``, and the injected block is cut at a character budget —
    so which skill gets in when they do not all fit is a question about two stamps, and a store
    that stamps them from a wall clock cannot be asked it.
    """

    def __init__(self) -> None:
        self._at = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)

    def advance(self, seconds: float) -> None:
        self._at += timedelta(seconds=seconds)

    def iso(self) -> str:
        return self._at.isoformat().replace("+00:00", "Z")


def store_at(tmp_path: Path, clock: Clock | None = None) -> SkillStore:
    return SkillStore(tmp_path / "skills", now=(clock or Clock()).iso)


def write_raw(directory: Path, skill_id: str, **changes: object) -> Path:
    """A skill file written by hand, which is the case the store has to survive.

    Everything but the keys named in ``changes`` is a well-formed default, so a test about one
    broken key is a test about that key and not about the eight others.
    """
    payload: dict[str, object] = {
        "id": skill_id,
        "name": "hand-written",
        "prompt": "an instruction typed in an editor",
        "enabled": True,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "source": "manual",
        "conversation_id": "",
        "summary": "",
    }
    payload.update(changes)
    path = directory / f"{skill_id}.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- create / write


def test_a_created_skill_is_one_file_named_after_the_id_it_contains(tmp_path: Path):
    store = store_at(tmp_path)
    skill = store.create(name="Tidy diffs", prompt="Show the diff before the summary.")

    path = store.path_for(skill.id)
    assert path.is_file()
    assert path.name == f"{skill.id}.json", "the name and the id are the same thing, on purpose"
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert set(raw) == SKILL_KEYS, (
        "every key is written even when empty, so a hand-editor can see what the keys are called"
    )
    assert (raw["name"], raw["prompt"], raw["enabled"]) == (
        "Tidy diffs",
        "Show the diff before the summary.",
        True,
    )
    assert raw["created_at"] == raw["updated_at"]


def test_a_create_makes_the_directory_but_a_read_never_does(tmp_path: Path):
    """A fresh install has no skills directory, and reading that fact must not create one."""
    store = store_at(tmp_path)
    assert store.load() == ()
    assert store.skills() == []
    assert not (tmp_path / "skills").exists()

    store.create(name="first", prompt="do the thing")
    assert (tmp_path / "skills").is_dir()


def test_internal_whitespace_in_a_name_is_collapsed_and_an_empty_name_is_refused(
    tmp_path: Path,
):
    store = store_at(tmp_path)
    skill = store.create(name="  review   before  merge  ", prompt="read the diff first")
    assert skill.name == "review before merge"

    with pytest.raises(SkillError) as refused:
        store.create(name="   ", prompt="anything")
    assert refused.value.fields == ("name",)
    with pytest.raises(SkillError) as refused:
        store.create(name="no prompt", prompt="   \n  ")
    assert refused.value.fields == ("prompt",)


def test_a_prompt_longer_than_the_old_cap_is_written_whole_and_counted_out(tmp_path: Path):
    """ADR-094: nothing bounds the stored instruction, and the budget that remains is the one on a
    turn — measured where it is applied, which is the block, not the file.

    A skill longer than the budget is left out **whole** and counted. That is the rule this replaces
    the cap with: the person gets a row that says the skill is not reaching a turn and a setting to
    raise, instead of a refusal to save the words at all.
    """
    store = store_at(tmp_path)
    skill = store.create(name="long", prompt="x" * 50_000)
    assert skill.prompt == "x" * 50_000
    assert (tmp_path / "skills" / f"{skill.id}.json").stat().st_size > 50_000

    at_the_shipped_budget = store.context_block(4_000)
    assert at_the_shipped_budget.text == SKILL_HEADER, (
        "the header alone — half an instruction is a different instruction, so the skill is out "
        "whole rather than cut to fit"
    )
    assert (at_the_shipped_budget.included, at_the_shipped_budget.omitted) == (0, 1)

    with_room = store.context_block(60_000)
    assert (with_room.included, with_room.omitted) == (1, 0), "the same skill, a bigger budget"


# ------------------------------------------------------------------------------- reading


def test_a_file_that_is_not_json_is_named_and_costs_every_other_skill_nothing(tmp_path: Path):
    directory = tmp_path / "skills"
    store = SkillStore(directory)
    store.create(name="keep me", prompt="still here")
    (directory / "typo.json").write_text("{ this is not json", encoding="utf-8")

    reopened = SkillStore(directory)
    problems = reopened.load()

    assert len(problems) == 1 and "typo.json" in problems[0]
    assert [skill.name for skill in reopened.skills()] == ["keep me"]

    surface = reopened.surface(enabled=True, max_context_chars=4_000)
    assert surface.problems == problems, "the panel has to be able to say why one is missing"
    assert surface.counts["broken"] == 1


def test_a_key_that_is_not_one_of_the_skill_keys_is_reported_not_ignored(tmp_path: Path):
    """``extra="forbid"`` is the whole point of this test.

    A file with ``"promt"`` in it would otherwise load as a skill with no prompt: it appears in
    the list, it does nothing, and nothing on the surface says so.
    """
    directory = tmp_path / "skills"
    directory.mkdir()
    path = write_raw(directory, "skill_0000000000000001")
    path.write_text(
        json.dumps(
            {
                "id": "skill_0000000000000001",
                "name": "typo",
                "promt": "the prompt, misspelled",
                "enabled": True,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    store = SkillStore(directory)
    problems = store.load()
    assert len(problems) == 1
    assert "promt" in problems[0], "the message has to name the key that is not understood"
    assert store.skills() == []


def test_a_file_named_for_one_id_and_an_id_inside_for_another_is_reported(tmp_path: Path):
    """Not renamed, not repaired: an edit by id needs exactly one file to land on."""
    directory = tmp_path / "skills"
    directory.mkdir()
    write_raw(directory, "skill_0000000000000001", id="skill_0000000000000002")

    store = SkillStore(directory)
    problems = store.load()
    assert len(problems) == 1
    assert "skill_0000000000000001" in problems[0] and "skill_0000000000000002" in problems[0]
    assert store.skills() == []


def test_an_id_that_is_not_the_shape_this_build_makes_is_reported(tmp_path: Path):
    directory = tmp_path / "skills"
    directory.mkdir()
    write_raw(directory, "my-favourite-skill", id="my-favourite-skill")

    store = SkillStore(directory)
    problems = store.load()
    assert len(problems) == 1
    assert "16 lower-case hex" in problems[0]
    assert store.skills() == []


def test_a_hand_made_copy_of_a_skill_file_is_reported_rather_than_loaded_twice(tmp_path: Path):
    """The consequence of the name rule, checked instead of asserted in a comment.

    A second file cannot be written under an id that is already taken — the *name* is taken — so an
    update by id always has exactly one file to land on. Copying a skill file is the only way to
    get two files carrying one id, and the copy is the one that fails to load.
    """
    store = store_at(tmp_path)
    skill = store.create(name="kept", prompt="one instruction")
    copy = store.path_for(skill.id).with_name("copy-of-it.json")
    copy.write_text(json.dumps(skill.as_file()), encoding="utf-8")

    reopened = SkillStore(tmp_path / "skills")
    problems = reopened.load()

    assert [row.name for row in reopened.skills()] == ["kept"]
    assert len(problems) == 1 and "copy-of-it.json" in problems[0]


def test_a_refresh_picks_up_an_edit_made_in_an_editor_while_the_app_runs(tmp_path: Path):
    store = store_at(tmp_path)
    skill = store.create(name="before", prompt="the old instruction")

    path = store.path_for(skill.id)
    path.write_text(
        json.dumps({**skill.as_file(), "name": "after", "prompt": "the new instruction"}),
        encoding="utf-8",
    )

    held = store.get(skill.id)
    assert held is not None and held.name == "before", (
        "the edit is not picked up by magic — the refresh is what makes the file the record"
    )
    assert store.reload() == ()
    reloaded = store.get(skill.id)
    assert reloaded is not None and (reloaded.name, reloaded.prompt) == (
        "after",
        "the new instruction",
    )


# ----------------------------------------------------------------------------- updating


def test_an_update_changes_the_fields_it_named_and_restamps_the_one_it_did_not(
    tmp_path: Path,
):
    clock = Clock()
    store = store_at(tmp_path, clock)
    skill = store.create(name="review", prompt="read the diff", summary="from a chat")
    clock.advance(60)

    updated = store.update(skill.id, enabled=False)
    assert updated is not None
    assert (updated.name, updated.prompt, updated.summary) == (
        "review",
        "read the diff",
        "from a chat",
    ), "a patch that names one field must not rewrite the others"
    assert updated.enabled is False
    assert updated.created_at == skill.created_at
    assert updated.updated_at == clock.iso()
    assert json.loads(store.path_for(skill.id).read_text(encoding="utf-8"))["enabled"] is False


def test_an_update_that_would_break_the_skill_leaves_the_file_alone(tmp_path: Path):
    store = store_at(tmp_path)
    skill = store.create(name="keep", prompt="the instruction")
    before = store.path_for(skill.id).read_text(encoding="utf-8")

    with pytest.raises(SkillError):
        store.update(skill.id, prompt="   ")
    assert store.path_for(skill.id).read_text(encoding="utf-8") == before
    still_there = store.get(skill.id)
    assert still_there is not None and still_there.prompt == "the instruction"


def test_an_update_to_a_skill_that_is_not_there_answers_none(tmp_path: Path):
    store = store_at(tmp_path)
    assert store.update("skill_0000000000000009", name="nobody") is None


def test_a_delete_removes_the_file_and_a_second_delete_answers_none(tmp_path: Path):
    store = store_at(tmp_path)
    skill = store.create(name="temporary", prompt="used once")
    path = store.path_for(skill.id)
    assert path.is_file()

    assert store.delete(skill.id) is not None
    assert not path.exists()
    assert store.get(skill.id) is None
    assert store.delete(skill.id) is None
    assert store.reload() == () and store.skills() == [], "the file is the record, both ways"


# ------------------------------------------------------------------------- order and count


def test_the_list_is_in_creation_order_and_toggling_a_skill_does_not_reorder_it(
    tmp_path: Path,
):
    clock = Clock()
    store = store_at(tmp_path, clock)
    store.create(name="first", prompt="one")
    clock.advance(1)
    second = store.create(name="second", prompt="two")

    assert [skill.name for skill in store.skills()] == ["first", "second"]
    store.update(second.id, enabled=False)
    assert [skill.name for skill in store.skills()] == ["first", "second"]
    assert [skill.name for skill in store.skills(only_enabled=True)] == ["first"]


def test_the_counts_are_the_directories_totals_not_the_rows_the_panel_was_given(tmp_path: Path):
    clock = Clock()
    store = store_at(tmp_path, clock)
    store.create(name="on", prompt="one")
    clock.advance(1)
    off = store.create(name="off", prompt="two")
    clock.advance(1)
    store.create(name="distilled", prompt="three", source="conversation", conversation_id="c1")
    store.update(off.id, enabled=False)
    directory = store.directory
    (directory / "broken.json").write_text("nope", encoding="utf-8")
    store.reload()

    assert store.counts() == {
        "skills": 3,
        "enabled": 2,
        "from_conversation": 1,
        "downloaded": 0,
        "broken": 1,
    }


def test_a_surface_that_had_to_cut_the_list_says_so(tmp_path: Path):
    store = store_at(tmp_path)
    for index in range(4):
        store.create(name=f"skill {index}", prompt="one line")

    surface = store.surface(enabled=True, max_context_chars=4_000, limit=3)
    assert len(surface.skills) == 3
    assert surface.truncated is True
    assert surface.counts["skills"] == 4, "the count is the total, the list is the page"
    assert store.surface(enabled=True, max_context_chars=4_000).truncated is False
    assert SKILL_LIMIT > 3


# ------------------------------------------------------------------- the injected block


def test_the_block_is_the_header_plus_the_activated_skills_in_order(tmp_path: Path):
    clock = Clock()
    store = store_at(tmp_path, clock)
    store.create(name="first", prompt="do this first")
    clock.advance(1)
    off = store.create(name="switched off", prompt="never mind")
    clock.advance(1)
    store.create(name="second", prompt="then this")
    store.update(off.id, enabled=False)

    block = store.context_block(4_000)
    assert block.text.startswith(SKILL_HEADER)
    assert "## first" in block.text and "## second" in block.text
    assert "switched off" not in block.text
    assert block.text.index("## first") < block.text.index("## second")
    assert (block.included, block.omitted) == (2, 0)
    assert block.chars == len(block.text)


def test_the_header_says_a_skill_grants_no_capability(tmp_path: Path):
    """The sentence is in the message that carries the instructions, not only in the docs."""
    assert "never approves a tool call" in SKILL_HEADER


def test_a_skill_that_does_not_fit_is_left_out_whole_and_a_later_shorter_one_still_gets_in(
    tmp_path: Path,
):
    clock = Clock()
    store = store_at(tmp_path, clock)
    long_skill = store.create(name="long", prompt="x" * 300)
    clock.advance(1)
    store.create(name="short", prompt="be brief")

    budget = len(SKILL_HEADER) + 100  # the long piece is ~309 characters, the short one ~18
    block = store.context_block(budget)

    assert block.included == 1 and block.omitted == 1
    assert "## short" in block.text and "## long" not in block.text
    assert long_skill.prompt[:40] not in block.text, (
        "half an instruction is a different instruction — the person switched on the whole one"
    )
    assert len(block.text) <= budget


def test_a_budget_that_does_not_even_hold_the_header_injects_nothing(tmp_path: Path):
    store = store_at(tmp_path)
    store.create(name="one", prompt="a prompt")
    block = store.context_block(len(SKILL_HEADER) - 1)
    assert block.text == ""
    assert (block.included, block.omitted) == (0, 1), "the panel still counts what was left out"


def test_nothing_is_injected_when_there_are_no_activated_skills(tmp_path: Path):
    store = store_at(tmp_path)
    skill = store.create(name="off", prompt="a prompt")
    store.update(skill.id, enabled=False)
    block = store.context_block(4_000)
    assert (block.text, block.included, block.omitted) == ("", 0, 0)


# ----------------------------------------------------------------------------- the surface


def test_the_surface_carries_the_directory_the_budget_and_what_the_budget_did(tmp_path: Path):
    clock = Clock()
    store = store_at(tmp_path, clock)
    store.create(name="fits", prompt="short one")
    clock.advance(1)
    store.create(name="does not fit", prompt="y" * 500)

    surface = store.surface(enabled=True, max_context_chars=len(SKILL_HEADER) + 60)
    assert surface.dir == str(tmp_path / "skills")
    assert surface.max_context_chars == len(SKILL_HEADER) + 60
    assert (surface.injected, surface.omitted) == (1, 1)
    assert [skill.name for skill in surface.skills] == ["fits", "does not fit"], (
        "the list is everything the person has, not everything that fit"
    )


def test_a_surface_with_injection_switched_off_reports_nothing_injected(tmp_path: Path):
    store = store_at(tmp_path)
    store.create(name="one", prompt="a prompt")
    surface = store.surface(enabled=False, max_context_chars=4_000)
    assert (surface.enabled, surface.injected, surface.omitted) == (False, 0, 0)
    assert len(surface.skills) == 1, "the skills are still there, they are just not in the turn"
