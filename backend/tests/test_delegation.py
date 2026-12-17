"""``[delegation]`` resolved into a worker, or into the reasons it was not.

The order of these tests is the order :meth:`DelegationService.prepare` enforces, which is the
order ADR-028 sets its threat model out in: the capability has to be switched on in a file, the
worker has to be a *pinned* definition like any other server, the directory has to exist and take
writes before anything is spawned into it, and the worker must not be pointed at the one inference
slot this machine has.

What every refusal here is tested for is not only the outcome but the *sentence*. A process that
starts with a broken delegation row still has to answer turns, and the person has to be able to
find out why there is no worker without reading source — so each test asserts the reason names the
thing they would have to change.

Nothing in this file spawns a process. The spawn, the kernel guard around it and the tool call that
reaches it are ``test_delegation_gate.py`` and ``test_process_guard.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from maximus.config import AppConfig, DelegationConfig, LLMConfig
from maximus.delegation import DelegationService
from maximus.delegation.service import engine_endpoint_for
from maximus.mcp.own import OwnServer

#: The endpoint these tests pretend this process is asking. A real one, spelled the way Strata
#: spells it, because the clash check compares strings and a fake-looking string would let a
#: comparison bug hide in the fudge factor between two spellings.
ENGINE = "http://127.0.0.1:8080"


def row(
    name: str = "worker",
    *,
    env: dict[str, str] | None = None,
    enabled: bool = True,
) -> OwnServer:
    """A definition as ``mcp/own.py`` loads one, with the pinned command line a worker needs."""
    return OwnServer(
        name=name,
        command="node",
        args=("C:\\tools\\worker\\index.js",),
        env=dict(env or {}),
        enabled=enabled,
    )


def service(
    *,
    enabled: bool = True,
    entry: str = "worker",
    working_directory: str = "",
    timeout_s: float = 300.0,
    max_output_chars: int = 8_000,
    max_per_turn: int = 1,
    inference: str = "external",
    engine_endpoint: str = ENGINE,
    engine_name: str = "strata",
) -> DelegationService:
    return DelegationService(
        DelegationConfig(
            enabled=enabled,
            entry=entry,
            working_directory=working_directory,
            timeout_s=timeout_s,
            max_output_chars=max_output_chars,
            max_per_turn=max_per_turn,
            inference=inference,  # type: ignore[arg-type]
        ),
        engine_endpoint=engine_endpoint,
        engine_name=engine_name,
    )


# ----------------------------------------------------------------- the off state is the shipped one


def test_no_worker_is_resolved_until_a_file_says_otherwise(tmp_path: Path) -> None:
    """The default is off, and off is quiet: no plan, and no problem line either.

    A refusal would be wrong here. Nothing was asked for, so there is nothing to explain, and a
    startup log full of sentences about a capability nobody enabled is how a real refusal gets
    learned to be ignored.
    """
    plan = service(enabled=False, working_directory=str(tmp_path)).prepare([row()])
    assert plan.spec is None
    assert plan.problems == ()
    assert plan.working_directory == ""


def test_the_section_names_no_worker_of_its_own() -> None:
    """There is no default row. A worker is a program this application does not ship."""
    config = DelegationConfig()
    assert config.enabled is False
    assert config.entry == "worker", "a name to write a definition under, not a program to run"
    assert config.working_directory == ""


# ------------------------------------------------------------------- the definition has to be there


def test_an_entry_naming_nothing_this_build_knows_is_refused_with_the_list(tmp_path: Path) -> None:
    """The half of the answer that is *absence*, spelled out.

    Setting ``[delegation].enabled`` without writing the row is the obvious mistake, and the
    sentence has to carry both halves: that the row is what is missing, and which names this build
    does know about.
    """
    plan = service(working_directory=str(tmp_path), entry="helper").prepare(
        [row("worker"), row("browser")]
    )
    assert plan.spec is None
    assert len(plan.problems) == 1
    problem = plan.problems[0]
    assert "'helper'" in problem
    assert "browser, worker" in problem, "the names that *are* there, so the typo is visible"
    assert "write it there, with a pinned version" in problem


def test_an_empty_entry_is_refused_rather_than_guessed(tmp_path: Path) -> None:
    plan = service(working_directory=str(tmp_path), entry="   ").prepare([row()])
    assert plan.spec is None
    assert "names no tool-server definition" in plan.problems[0]


def test_a_row_that_is_switched_off_is_not_started_as_a_worker(tmp_path: Path) -> None:
    """Two switches, and the sentence says which is which.

    The definition's own ``enabled`` decides whether that program may run at all; ``[delegation]``
    decides whether it runs *as a worker*. Collapsing them would make the panel's row switch a way
    to enable delegation, which is a decision that belongs in a file.
    """
    plan = service(working_directory=str(tmp_path)).prepare([row(enabled=False)])
    assert plan.spec is None
    problem = plan.problems[0]
    assert "switched off in the tool-server definitions" in problem
    assert "row's own switch decides whether that program may run at all" in problem


# ---------------------------------------------------------------- the directory, before the spawn


def test_the_directory_is_resolved_to_an_absolute_path_and_handed_to_the_spawn(
    tmp_path: Path,
) -> None:
    """The path is resolved once, at startup, and the spawn gets it (ADR-028's third property).

    Nothing in this build checks a command string for a ``cd``: the directory is an argument to
    ``create_subprocess``, which is the only enforcement that is not a suggestion.
    """
    nested = tmp_path / "scratch"
    nested.mkdir()
    plan = service(working_directory=str(nested)).prepare([row()])
    assert plan.spec is not None
    assert plan.spec.cwd == str(nested.resolve())
    assert plan.working_directory == str(nested.resolve())


def test_a_relative_directory_is_refused(tmp_path: Path) -> None:
    """A relative one means whatever directory the *shell* happened to start this process in."""
    plan = service(working_directory="scratch").prepare([row()])
    assert plan.spec is None
    assert "not an absolute path" in plan.problems[0]


def test_a_missing_directory_is_reported_and_never_created(tmp_path: Path) -> None:
    """This build does not create the path a person typed.

    Making a directory out of a typo would put a code-execution worker somewhere nobody chose, and
    the panel would then report a directory that only exists because the refusal needed one.
    """
    missing = tmp_path / "does-not-exist"
    plan = service(working_directory=str(missing)).prepare([row()])
    assert plan.spec is None
    assert "does not exist" in plan.problems[0]
    assert not missing.exists(), "the refusal did not leave a directory behind"
    # The directory that was asked for is still reported, so the panel can show it beside the
    # sentence explaining why nothing is running in it.
    assert plan.working_directory == str(missing.resolve())


def test_a_path_that_is_a_file_is_refused_as_what_it_is(tmp_path: Path) -> None:
    not_a_directory = tmp_path / "a-file.txt"
    not_a_directory.write_text("x", encoding="utf-8")
    plan = service(working_directory=str(not_a_directory)).prepare([row()])
    assert plan.spec is None
    assert "is not a directory" in plan.problems[0]


def test_an_empty_directory_refuses_the_worker_rather_than_choosing_one(tmp_path: Path) -> None:
    plan = service(working_directory="").prepare([row()])
    assert plan.spec is None
    assert "will not choose one for it" in plan.problems[0]


# ------------------------------------------------------------------- its own inference, or nothing


def test_a_worker_on_the_shared_inference_slot_does_not_run(tmp_path: Path) -> None:
    """ADR-028's seventh property, from the config side.

    The refusal is the whole point of the field: this machine's inference server answers one
    request at a time, so a worker sharing it holds the assistant's own answer for the duration of
    the delegation.
    """
    plan = service(working_directory=str(tmp_path), inference="shared").prepare([row()])
    assert plan.spec is None
    problem = plan.problems[0]
    assert "answers one request at a time" in problem
    assert "Set it to 'external'" in problem


@pytest.mark.parametrize(
    "key",
    ["OPENAI_BASE_URL", "OPENAI_API_BASE", "OPENAI_API_BASE_URL", "ANTHROPIC_BASE_URL",
     "OLLAMA_BASE_URL"],
)
def test_a_worker_whose_own_configuration_points_at_this_engine_does_not_run(
    tmp_path: Path, key: str
) -> None:
    """The same property, from the definition side: the row says where its inference lives.

    All five spellings are checked because they are the five the three SDK ecosystems use for a
    base URL, and the check is exact rather than a substring search — a variable that happens to
    *mention* an address is not a worker configured to ask it.
    """
    plan = service(working_directory=str(tmp_path)).prepare([row(env={key: ENGINE})])
    assert plan.spec is None
    problem = plan.problems[0]
    assert key in problem
    assert ENGINE in problem
    assert "Point the worker at a different engine." in problem


def test_the_clash_check_compares_the_endpoint_not_the_string(tmp_path: Path) -> None:
    """A trailing slash and a different case are the same endpoint.

    Refusing on a spelling difference would be a check that fires when it is inconvenient, which is
    how people learn to stop trusting checks.
    """
    plan = service(working_directory=str(tmp_path)).prepare(
        [row(env={"OPENAI_BASE_URL": ENGINE.upper().rstrip("/") + "/"})]
    )
    assert plan.spec is None
    assert "OPENAI_BASE_URL" in plan.problems[0]


def test_a_worker_with_its_own_engine_runs(tmp_path: Path) -> None:
    plan = service(working_directory=str(tmp_path)).prepare(
        [row(env={"OPENAI_BASE_URL": "http://127.0.0.1:11434"})]
    )
    assert plan.spec is not None
    assert plan.problems == ()


def test_no_clash_is_claimed_when_this_process_asks_no_address(tmp_path: Path) -> None:
    """``custom`` has no default endpoint, so there is nothing to compare against.

    Saying "this worker clashes" without knowing what this process asks would be a claim about a
    fact this build does not have.
    """
    custom = service(working_directory=str(tmp_path), engine_endpoint="", engine_name="custom")
    plan = custom.prepare([row(env={"OPENAI_BASE_URL": ENGINE})])
    assert plan.spec is not None


def test_engine_endpoint_falls_back_to_what_the_engine_uses_by_default() -> None:
    """The clash check compares against the real endpoint, not against the config string.

    ``llm.base_url`` empty means "the address this engine uses by default", which is the same
    resolution the LLM layer applies.
    """
    assert engine_endpoint_for(AppConfig(llm=LLMConfig(engine="strata", base_url=""))) == (
        "http://127.0.0.1:8080",
        "strata",
    )
    assert engine_endpoint_for(
        AppConfig(llm=LLMConfig(engine="custom", base_url="http://127.0.0.1:9999/v1"))
    ) == ("http://127.0.0.1:9999/v1", "custom")


# ------------------------------------------------------------------- what an armed plan carries


def test_the_worker_spec_carries_the_directory_and_asks_for_the_kernel_guard(
    tmp_path: Path,
) -> None:
    """The two things that make a worker row different from any other row.

    ``cwd`` and ``kernel_guard`` are never read from a config file: only this section sets them.
    And the guard is asked for here rather than inferred by the hub from the server's name, because
    "is this the worker" is a fact about the configuration, not about a string.
    """
    plan = service(working_directory=str(tmp_path)).prepare([row()])
    spec = plan.spec
    assert spec is not None
    assert spec.cwd == str(tmp_path.resolve())
    assert spec.kernel_guard is True
    assert spec.source == "maximus", "a worker is an owned row, so the panel can switch it off"
    assert spec.command == "node" and spec.args == ("C:\\tools\\worker\\index.js",), (
        "the pinned argv, unchanged: delegation does not rewrite a command line"
    )


def test_an_ordinary_definition_asks_for_neither() -> None:
    """The control on the test above. A row that is not the worker gets no guard and no cwd."""
    spec = OwnServer(name="browser", command="npx", args=("@playwright/mcp@0.0.83",)).spec()
    assert spec.cwd == ""
    assert spec.kernel_guard is False


def test_the_guard_is_not_a_field_a_config_file_can_turn_on(tmp_path: Path) -> None:
    """``ServerSpec`` is built from a definitions file; neither field appears in that reader.

    If a discovered row could set ``kernel_guard``, a server in someone else's configuration could
    ask for the same treatment the worker gets — and if it could set ``cwd``, the directory rule
    would be a suggestion written by whoever owns the file.
    """
    from dataclasses import fields

    from maximus.mcp.discovery import ServerSpec

    defaults = {f.name: f.default for f in fields(ServerSpec)}
    assert defaults["cwd"] == ""
    assert defaults["kernel_guard"] is False


def test_the_describe_line_names_the_directory_it_was_given(tmp_path: Path) -> None:
    """The startup log has to say where a worker will stand, because that is the fact a person
    cannot get from the config file they already read."""
    from maximus.mcp.discovery import ServerSpec

    plain = ServerSpec(name="browser", command="npx").describe()
    assert "cwd" not in plain
    worker = ServerSpec(name="worker", command="node", cwd=str(tmp_path)).describe()
    assert worker["cwd"] == str(tmp_path)


# ------------------------------------------------------------------- the bounds, read per call


def test_the_bounds_are_this_section_s_not_the_tool_servers(tmp_path: Path) -> None:
    """ADR-028's second property: no defaults inherited from ``[mcp]``.

    A limit measured against a browser is not a limit for a shell, so the runner reads these three
    numbers off the delegation section and nothing else.
    """
    armed = service(
        working_directory=str(tmp_path), timeout_s=42.5, max_output_chars=1234, max_per_turn=3
    )
    armed.prepare([row()])
    assert armed.timeout_s == 42.5
    assert armed.max_output_chars == 1234
    assert armed.max_per_turn == 3
    assert armed.armed is True
    assert armed.server == "worker"
    assert armed.is_worker("worker") is True
    assert armed.is_worker("playwright") is False
    assert armed.is_worker("") is False


def test_the_bounds_are_validated_at_load() -> None:
    """A zero timeout or a huge output is refused at load, not by a check at call time."""
    from pydantic import ValidationError

    for bad in (
        {"timeout_s": 1.0},
        {"timeout_s": 7200.0},
        {"max_output_chars": 10},
        {"max_output_chars": 500_000},
        {"max_per_turn": 0},
        {"max_per_turn": 99},
        {"inference": "both"},
    ):
        with pytest.raises(ValidationError):
            DelegationConfig(**bad)


# ------------------------------------------------------------------- one turn's budget


def test_the_per_turn_slot_counts_one_turn_at_a_time() -> None:
    """The counter is one slot, because the runtime holds exactly one turn (ADR-043).

    A map keyed by turn id would be a map that only ever grows, and a count that never resets is
    how a per-turn limit becomes a per-process one.
    """
    bound = service(max_per_turn=2)
    assert bound.over_turn_limit("t1") is False
    assert bound.count_delegation("t1") == 1
    assert bound.over_turn_limit("t1") is False
    assert bound.count_delegation("t1") == 2
    assert bound.over_turn_limit("t1") is True
    # A new turn starts the count again, and the old turn's count stops being readable.
    assert bound.over_turn_limit("t2") is False
    assert bound.count_delegation("t2") == 1
    assert bound.turn_count == 1


def test_a_turn_that_has_not_delegated_yet_is_never_over_its_limit() -> None:
    """``over_turn_limit`` on an unknown turn id answers no, not "the last turn's count"."""
    bound = service(max_per_turn=1)
    bound.count_delegation("t1")
    assert bound.over_turn_limit("t2") is False


# ------------------------------------------------------------------- what the window is told


def test_the_status_keeps_enabled_and_armed_apart(tmp_path: Path) -> None:
    """``enabled`` is what the file says; ``armed`` is what this process could resolve.

    A row that reads *enabled* while nothing is armed is the fake success this build refuses
    everywhere else, so the two are separate fields on the wire and a refusal travels with them.
    """
    refused_service = service(working_directory=str(tmp_path / "gone"))
    assert refused_service.prepare([row()]).spec is None
    status = refused_service.status(connected=False)
    assert status.enabled is True and status.armed is False and status.available is False
    assert status.connected is False
    assert status.problems and "does not exist" in status.problems[0]

    armed_service = service(working_directory=str(tmp_path))
    armed_service.prepare([row()])
    armed = armed_service.status(connected=True)
    assert armed.available is True and armed.armed is True and armed.connected is True
    assert armed.cwd == str(tmp_path.resolve())
    assert armed.problems == ()


def test_a_machine_that_could_run_a_worker_says_so_even_when_the_worker_is_refused(
    tmp_path: Path,
) -> None:
    """The one case where ``available`` and ``armed`` are not the same answer.

    The definition is there and the directory is usable; what refused the worker is this build's
    own rule about inference. "There is nowhere to put it" and "it is there and this build said no"
    send a person to different things to change, so they arrive as different fields.
    """
    refused = service(working_directory=str(tmp_path), inference="shared")
    assert refused.prepare([row()]).spec is None
    status = refused.status(connected=False)
    assert status.available is True, "the machine has the definition and the directory"
    assert status.armed is False, "and this build still will not spawn it"


def test_a_startup_refusal_is_offered_to_the_panel_as_well(tmp_path: Path) -> None:
    """The same strings go to the log, to ``session.hello`` and to the tool-server panel.

    A refusal that only reaches the log is a refusal that looks like a missing feature.
    """
    armed_service = service(working_directory=str(tmp_path / "gone"))
    armed_service.prepare([row()])
    assert armed_service.surface_problems() == armed_service.plan.problems
    assert armed_service.surface_problems(), "the panel's problem list is fed from here"


def test_the_card_note_names_the_directory_the_spawn_was_given(tmp_path: Path) -> None:
    """ADR-028's sixth property, the half that lives in the service.

    The sentence is built from the resolved plan, not from anything the model repeated: a card that
    names a directory the worker was not started in is worse than no card.
    """
    armed_service = service(working_directory=str(tmp_path))
    armed_service.prepare([row()])
    note = armed_service.card_note()
    assert str(tmp_path.resolve()) in note
    assert "separate program" in note
    assert "no session token" in note


def test_an_unarmed_service_adds_no_card_note() -> None:
    """No directory was resolved, so there is nothing to name — and no sentence to invent."""
    assert service(working_directory="").card_note() == ""
