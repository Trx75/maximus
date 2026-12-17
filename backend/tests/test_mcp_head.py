"""The head gate: which servers may act while the person is watching (ADR-092, ADR-110).

Three layers, one decision. The definitions file holds the grant by name; the registry turns
the grant plus the chip into which tools are on the offer; and the row carries the reason so
the panel can show a switch instead of a vanished tool. Each layer is tested at its own seam
here, and the wire tests in ``test_server_ws.py`` cover the click that moves all three.

The polarity is the thing to read first. Every other list in the definitions file names what
is *refused*, so something new needs nothing written to be usable. This one names what is
*allowed*, so something new arrives blocked. That direction is a decision, not an accident,
and ``test_a_server_added_next_week_arrives_blocked`` is what keeps it one.

ADR-110 added the mirror of that key, ``head_refused``, and that is the second half to read: the
watched surfaces — the browser this build opened and any server acting on the desktop — start
allowed, so for them the *absence* of a name is the permission. Two lists with opposite defaults
sit in one file now, and the tests below show each half reading one list and never the other's. A
name in the wrong list is inert, which is the failure mode most likely to be got backwards, and it
is pinned here as deliberately as the polarity above is.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from maximus.mcp.own import McpServerStore, McpStoreError, OwnServer
from maximus.mcp.registry import ToolRegistry


def tool(name: str, schema: dict[str, Any] | None = None) -> dict[str, Any]:
    """An advertised tool, in the shape the SDK returns (measured: ``inputSchema``)."""
    return {"name": name, "description": f"the {name} tool", "inputSchema": schema or {}}


# ------------------------------------------------------------------------ the file

def test_a_head_grant_round_trips_through_the_file_it_writes(tmp_path: Path):
    store = McpServerStore(tmp_path / "mcp_servers.json")
    store.load()
    store.add(OwnServer(name="github", command="docker", args=("mcp/github",)))
    store.set_head_allowed("github", True)

    written = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    assert written["head_allowed"] == ["github"]

    again = McpServerStore(tmp_path / "mcp_servers.json")
    assert again.load() == ()
    assert again.is_head_allowed("github") is True
    assert again.head_allowed_names == frozenset({"github"})


def test_taking_the_grant_back_removes_the_key_rather_than_emptying_it(tmp_path: Path):
    """An empty list is not a decision, and a reader cannot tell one from "nothing decided"."""
    store = McpServerStore(tmp_path / "mcp_servers.json")
    store.load()
    store.set_head_allowed("github", True)
    store.set_head_allowed("github", False)

    written = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    assert "head_allowed" not in written, written

    again = McpServerStore(tmp_path / "mcp_servers.json")
    again.load()
    assert again.head_allowed_names == frozenset()
    assert again.is_head_allowed("github") is False


def test_a_grant_for_a_name_that_could_never_match_is_refused_with_the_rule_it_broke(
    tmp_path: Path,
):
    store = McpServerStore(tmp_path / "mcp_servers.json")
    store.load()
    with pytest.raises(McpStoreError) as raised:
        store.set_head_allowed("GitHub MCP", True)
    assert raised.value.fields == ("name",)
    assert "lower-case letters" in raised.value.message
    assert store.head_allowed_names == frozenset()


def test_a_hand_written_grant_list_is_read_and_a_mistake_is_a_sentence(tmp_path: Path):
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps({"head_allowed": ["github", 42, "notes"]}), encoding="utf-8"
    )
    store = McpServerStore(path)
    problems = store.load()
    assert store.is_head_allowed("github") is True
    assert store.is_head_allowed("notes") is True
    assert len(problems) == 1 and "42" in problems[0], problems

    path.write_text(json.dumps({"head_allowed": "github"}), encoding="utf-8")
    store = McpServerStore(path)
    problems = store.load()
    assert any("must be a list of server names" in p for p in problems), problems


def test_the_grant_list_is_a_known_key_now(tmp_path: Path):
    """A key the writer knows must not read as a typo to the reader.

    The unknown-key problem line is the file's defence against a hand-edit that means nothing;
    it would be a false alarm against the one key this build writes by design.
    """
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps({"head_allowed": ["github"]}), encoding="utf-8")
    store = McpServerStore(path)
    assert store.load() == ()


def test_a_grant_names_a_server_this_file_defines_without_disturbing_it(tmp_path: Path):
    """``enabled`` says whether it starts; ``head_allowed`` says whether it may act once it has.

    Unlike ``dismissed``, this list is allowed to name a row the file also defines — the two
    questions have two answers, and refusing the pair would hide the second question.
    """
    store = McpServerStore(tmp_path / "mcp_servers.json")
    store.load()
    store.add(OwnServer(name="github", command="docker", args=("mcp/github",)))
    store.set_head_allowed("github", True)
    assert store.load() == ()
    entry = store.get("github")
    assert entry is not None and entry.enabled is True
    assert store.is_head_allowed("github") is True


# ------------------------------------------------------- the file, ADR-110's mirror key


def test_a_head_refusal_round_trips_through_the_file_it_writes(tmp_path: Path):
    """A watched surface switched off, held by name like every other decision (ADR-110)."""
    store = McpServerStore(tmp_path / "mcp_servers.json")
    store.load()
    store.set_head_refused("playwright", True)

    written = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    assert written["head_refused"] == ["playwright"]

    again = McpServerStore(tmp_path / "mcp_servers.json")
    assert again.load() == ()
    assert again.is_head_refused("playwright") is True
    assert again.head_refused_names == frozenset({"playwright"})


def test_taking_the_refusal_back_removes_the_key_rather_than_emptying_it(tmp_path: Path):
    """Same rule as the grant: an empty list is not a decision, and absence is the answer here."""
    store = McpServerStore(tmp_path / "mcp_servers.json")
    store.load()
    store.set_head_refused("playwright", True)
    store.set_head_refused("playwright", False)

    written = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    assert "head_refused" not in written, written

    again = McpServerStore(tmp_path / "mcp_servers.json")
    again.load()
    assert again.head_refused_names == frozenset()
    assert again.is_head_refused("playwright") is False


def test_the_two_head_keys_answer_opposite_questions_and_never_merge(tmp_path: Path):
    """One name may sit in both, and neither read is the other's answer (ADR-110).

    The store cannot tell a watched surface from an ordinary one — that needs an advertisement — so
    it does not try, and the pair is legal. What matters is that writing one never moves the other:
    a panel that routed a click to the wrong key would otherwise look like it had undone the right
    one.
    """
    store = McpServerStore(tmp_path / "mcp_servers.json")
    store.load()
    store.set_head_allowed("github", True)
    store.set_head_refused("github", True)
    assert store.is_head_allowed("github") is True
    assert store.is_head_refused("github") is True

    written = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    assert written["head_allowed"] == ["github"] and written["head_refused"] == ["github"]

    store.set_head_refused("github", False)
    written = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    assert written["head_allowed"] == ["github"], "the grant survived the mirror being cleared"
    assert "head_refused" not in written, written


def test_a_hand_written_refusal_list_is_read_and_a_mistake_is_a_sentence(tmp_path: Path):
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps({"head_refused": ["playwright", 42, "windows-mcp"]}), encoding="utf-8"
    )
    store = McpServerStore(path)
    problems = store.load()
    assert store.is_head_refused("playwright") is True
    assert store.is_head_refused("windows-mcp") is True
    assert len(problems) == 1 and "42" in problems[0], problems

    path.write_text(json.dumps({"head_refused": "playwright"}), encoding="utf-8")
    store = McpServerStore(path)
    problems = store.load()
    assert any("must be a list of server names" in p for p in problems), problems


def test_a_refusal_for_a_name_that_could_never_match_is_refused_with_the_rule_it_broke(
    tmp_path: Path,
):
    """The same name rule as every other key, because a name is a name in this file."""
    store = McpServerStore(tmp_path / "mcp_servers.json")
    store.load()
    with pytest.raises(McpStoreError) as raised:
        store.set_head_refused("Playwright MCP", True)
    assert raised.value.fields == ("name",)
    assert "lower-case letters" in raised.value.message
    assert store.head_refused_names == frozenset()


def test_the_refusal_list_is_a_known_key_now(tmp_path: Path):
    """A key this build writes by design must not read as a typo to its own reader."""
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps({"head_refused": ["playwright"]}), encoding="utf-8")
    store = McpServerStore(path)
    assert store.load() == ()


# ---------------------------------------------------------------------- the gate

def registry_with(
    *,
    headed: bool = False,
    allowed: tuple[str, ...] = (),
    exempt: tuple[str, ...] = (),
    refused: tuple[str, ...] = (),
) -> ToolRegistry:
    """A registry with two ordinary servers and one desktop one already advertised.

    ``search`` and ``notes`` stand for any server whose tools this build has classified;
    ``windows`` advertises ``ControlStatus``, which is what makes a desktop server a desktop
    server — the exemption is read from that row, not from its name. ``allowed`` and ``refused``
    are the gate's two halves (ADR-110): the ordinary rows that were granted, and the watched
    surfaces someone switched off.
    """
    registry = ToolRegistry(
        classify_overrides={
            "search:web_search": "read-only",
            "notes:read_note": "read-only",
            "brand-new:web_search": "read-only",
        },
        headed=headed,
        head_allowed=allowed,
        head_exempt=exempt,
        head_refused=refused,
    )
    registry.replace_server("search", [tool("web_search")])
    registry.replace_server("notes", [tool("read_note")])
    # ``Click`` is the measured windows-mcp name (capital C), classified in the shipped table.
    registry.replace_server("windows", [tool("ControlStatus"), tool("Click")])
    return registry


def offered(registry: ToolRegistry) -> list[str]:
    return sorted(spec.name for spec in registry.tools())


def test_head_mode_holds_back_every_server_the_chip_does_not_speak_for():
    registry = registry_with(headed=True)
    assert offered(registry) == ["windows_Click", "windows_ControlStatus"], (
        "the desktop server is exempt because it acts on the screen you are watching"
    )
    rows = {(r.server, r.remote_name): r for r in registry.rows("search")}
    assert (rows["search", "web_search"].offered, rows["search", "web_search"].reason) == (
        False,
        "head mode",
    )
    assert registry.resolve("search_web_search") is None
    assert registry.row_for("notes_read_note") is not None, (
        "the row stays so the panel can show the switch that would put it back"
    )


def test_granting_one_row_puts_its_tools_back_without_asking_the_server():
    registry = registry_with(headed=True)
    assert registry.resolve("search_web_search") is None
    registry.set_head_allowed("search", True)
    assert registry.resolve("search_web_search") is not None
    assert offered(registry) == ["search_web_search", "windows_Click", "windows_ControlStatus"]
    row = registry.row_for("search_web_search")
    assert row is not None and (row.offered, row.reason) == (True, "")
    registry.set_head_allowed("search", False)
    assert registry.resolve("search_web_search") is None


def test_a_desktop_server_is_exempt_by_what_it_advertises_not_by_its_name():
    registry = registry_with(headed=True)
    assert registry.is_head_exempt("windows") is True
    assert registry.is_head_exempt("search") is False
    # A second desktop server, under a name no list mentions, is exempt the same way.
    registry.replace_server("desktop-two", [tool("ControlStatus"), tool("Type")])
    assert registry.is_head_exempt("desktop-two") is True
    assert "desktop-two_ControlStatus" in offered(registry)


def test_the_browser_row_is_exempt_by_name_and_headless_mode_gates_nothing():
    registry = registry_with(headed=True, exempt=("playwright",))
    registry.replace_server("playwright", [tool("browser_navigate")])
    assert "playwright_browser_navigate" in offered(registry)

    headless = registry_with(headed=False)
    assert offered(headless) == [
        "notes_read_note",
        "search_web_search",
        "windows_Click",
        "windows_ControlStatus",
    ]


def test_the_browser_row_can_be_switched_off_and_comes_back_whole():
    """The acceptance, in the words the ROADMAP row asked for (ADR-110).

    A switched-off browser row stops appearing in the offer while headed and returns when switched
    back on — and its tool row stays the whole time, because the panel has to show the switch that
    puts it back rather than a tool that vanished.
    """
    registry = registry_with(headed=True, exempt=("playwright",))
    registry.replace_server(
        "playwright", [tool("browser_navigate"), tool("browser_snapshot")]
    )
    assert "playwright_browser_navigate" in offered(registry)
    registry.set_head_allowed("playwright", False)
    assert "playwright_browser_navigate" not in offered(registry)
    row = registry.row_for("playwright_browser_navigate")
    assert row is not None and (row.offered, row.reason) == (False, "head mode")
    assert registry.resolve("playwright_browser_snapshot") is None
    registry.set_head_allowed("playwright", True)
    assert offered(registry) == [
        "playwright_browser_navigate",
        "playwright_browser_snapshot",
        "windows_Click",
        "windows_ControlStatus",
    ]


def test_a_watched_surface_switched_off_is_held_back_and_the_grant_list_cannot_reopen_it():
    """The gate's two halves, one per kind of row, each reading one list (ADR-110).

    This is the test the ROADMAP row called the part most likely to be got backwards. A watched
    surface is refused only when it is named in the refusal list, so an entry in the *grant* list
    is the wrong key for it and changes nothing — and clearing the refusal, not adding a grant, is
    what puts it back.
    """
    registry = registry_with(headed=True)
    assert "windows_Click" in offered(registry), (
        "a watched surface starts allowed, as ADR-092 left it"
    )
    registry.set_head_allowed("windows", False)
    assert offered(registry) == [], "the desktop row is refused now, like an ungranted ordinary row"
    row = registry.row_for("windows_Click")
    assert row is not None and row.reason == "head mode", (
        "the row stays with a reason, so the panel shows the switch that would put it back"
    )
    registry.set_head_mode(headed=True, allowed=("windows",), refused=())
    assert "windows_Click" in offered(registry), (
        "the refusal was what held it back: a grant entry for this row is inert"
    )


def test_a_refusal_for_an_ordinary_row_is_the_wrong_key_and_changes_nothing():
    """The other direction of the same pin: the ordinary half reads only the grant list."""
    registry = registry_with(headed=True, allowed=("search",), refused=("search",))
    assert registry.resolve("search_web_search") is not None, (
        "a stray refusal against an ordinary row is inert rather than a trap"
    )


def test_the_switch_on_a_watched_surface_round_trips_without_losing_the_exemption():
    """Off, then on, and the row is still a watched surface the whole way (ADR-110).

    The exemption is a fact about the server — it advertises ``ControlStatus`` — and a person's
    switch does not change it, the same way a tool switch does not change a server's classification.
    """
    registry = registry_with(headed=True)
    registry.set_head_allowed("windows", False)
    assert registry.is_head_exempt("windows") is True
    assert offered(registry) == []
    registry.set_head_allowed("windows", True)
    assert offered(registry) == ["windows_Click", "windows_ControlStatus"]
    assert registry.is_head_exempt("windows") is True


def test_the_chip_moving_carries_both_halves_of_the_gate():
    """One call re-gates every row, and it needs both lists to do that (ADR-110)."""
    registry = registry_with(headed=False)
    assert "windows_Click" in offered(registry)
    registry.set_head_mode(headed=True, allowed=(), refused=("windows",))
    assert offered(registry) == []
    registry.set_head_mode(headed=True, allowed=(), refused=())
    assert offered(registry) == ["windows_Click", "windows_ControlStatus"]


def test_a_refusal_follows_the_advertisement_and_not_the_name():
    """A row stops being a watched surface when it stops advertising ``ControlStatus``.

    The refusal is keyed by name, like every decision in this file, and the *rule* that reads it is
    keyed on the advertisement. So a row that stops being a desktop falls back to the ordinary
    polarity — refused until granted — rather than keeping a permission it no longer earns.
    """
    registry = registry_with(headed=True, refused=("windows",))
    assert offered(registry) == []
    registry.replace_server("windows", [tool("Click")])
    assert registry.is_head_exempt("windows") is False
    assert offered(registry) == [], "now an ordinary row, and nobody ever granted it"
    registry.set_head_allowed("windows", True)
    assert "windows_Click" in offered(registry)


def test_a_server_added_next_week_arrives_blocked():
    """The polarity, checked. A new row is refused in head mode until it is named.

    Every veto list in the file works the other way round — an unlisted tool is allowed — and
    that is right for a veto. For a grant, the safe default is the one that needs no decision
    from a person who has not made one yet.
    """
    registry = registry_with(headed=True, allowed=("search",))
    registry.replace_server("brand-new", [tool("web_search")])
    assert registry.resolve("brand-new_web_search") is None
    row = registry.row_for("brand-new_web_search")
    assert row is not None and row.reason == "head mode"


def test_a_desktop_server_advertised_for_the_first_time_while_you_watch_is_not_blocked():
    """The exemption has to be read from the advertisement that is arriving, not the last one.

    A desktop server has no rows before its first advertisement, so a gate that asked the
    previous state would refuse its tools on the very advertisement that reveals it is a
    desktop server — and it would look like a working exemption until then.
    """
    registry = ToolRegistry(headed=True)
    problems = registry.replace_server("windows", [tool("ControlStatus"), tool("Click")])
    assert problems == ()
    assert "windows_ControlStatus" in offered(registry)
    assert "windows_Click" in offered(registry)


def test_switching_a_hidden_tool_on_by_hand_cannot_undo_the_head_gate():
    """Two switches, one gate. The per-tool switch answers for itself, not for the chip.

    Without this check the panel could offer a tool the chip has refused, from a row the
    person is looking at for a different reason — and the model would be shown a tool the
    head gate exists to hide.
    """
    registry = registry_with(headed=True)
    registry.set_tool_enabled("search", "web_search", False)
    problem = registry.set_tool_enabled("search", "web_search", True)
    assert problem == "", "the switch itself worked; the chip is a separate answer"
    row = registry.row_for("search_web_search")
    assert row is not None and (row.offered, row.reason) == (False, "head mode")
    assert registry.resolve("search_web_search") is None


def test_a_tool_switched_off_while_hidden_stays_off_when_the_chip_moves():
    """The chip moving out of the way uncovers the person's own decision, not a blank row.

    ``head mode`` is written only on a row that was actually offered, and a row is restored
    only from that reason — which is what makes this checkable rather than a matter of
    remembering which switch moved last.
    """
    registry = registry_with(headed=True)
    registry.set_tool_enabled("search", "web_search", False)
    assert registry.row_for("search_web_search") is not None
    registry.set_head_mode(headed=False, allowed=(), refused=())
    row = registry.row_for("search_web_search")
    assert row is not None and (row.offered, row.reason) == (False, "off")
    assert "search_web_search" not in offered(registry)


def test_the_chip_moving_back_lets_through_only_what_it_had_held_back():
    registry = registry_with(headed=True)
    assert offered(registry) == ["windows_Click", "windows_ControlStatus"]
    registry.set_head_mode(headed=False, allowed=(), refused=())
    assert offered(registry) == [
        "notes_read_note",
        "search_web_search",
        "windows_Click",
        "windows_ControlStatus",
    ]
    registry.set_head_mode(headed=True, allowed=("notes",), refused=())
    assert offered(registry) == ["notes_read_note", "windows_Click", "windows_ControlStatus"]


def test_a_name_taken_while_a_server_was_hidden_is_refused_on_the_way_back():
    """The one path that claims a name after the advertisement, asked the same question.

    A hidden server leaves its qualified names unclaimed, and another server can take one in
    the meantime. Putting the first back would overwrite the second's entry in the offer and
    in the validator map — a live change to a tool nobody is looking at, from a row someone is.
    """
    registry = ToolRegistry(
        classify_overrides={"a:b_c": "read-only", "a_b:c": "read-only"},
        headed=True,
    )
    registry.replace_server("a", [tool("b_c")])
    assert registry.resolve("a_b_c") is None, "held back, so the name is free"
    registry.replace_server("a_b", [tool("c")])
    registry.set_head_allowed("a_b", True)
    assert registry.resolve("a_b_c") is not None, "the granted server takes the free name"

    registry.set_head_allowed("a", True)
    kept = registry.resolve("a_b_c")
    assert kept is not None and kept.server == "a_b", "the other server keeps what it was given"
    refused = [r for r in registry.rows("a") if r.remote_name == "b_c"]
    assert len(refused) == 1 and (refused[0].offered, refused[0].reason) == (
        False,
        "name collision",
    )
    assert any("already holds" in p for p in registry.problems()), registry.problems()


def test_the_startup_log_names_the_servers_it_lets_through(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """In head mode this list is the difference between a tool the model can reach and one it
    cannot, and a person wondering why a server is silent should not have to open the file."""
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps({"head_allowed": ["github", "notes"]}), encoding="utf-8")
    store = McpServerStore(path)
    with caplog.at_level("INFO", logger="maximus.mcp"):
        store.load()
    lines = [r.getMessage() for r in caplog.records]
    assert any("allowed in head mode by hand" in line and "github, notes" in line for line in lines)
