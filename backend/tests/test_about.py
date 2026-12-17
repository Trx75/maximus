"""What the About panel can honestly say about the build it is running in (ADR-071).

The panel's whole claim is that it reports what it read. So these tests are mostly about the three
ways a read fails, and about the one failure that would be worse than a blank: a *wrong* date. A
panel that printed a file's modification time as "built on" would report the moment a folder was
copied, and nothing on the screen would say so.

Two of them are measurements of this checkout rather than of a fixture, and say which: the four
manifests and the licence report are real files, and the assertions are about the reader finding
what those files really declare.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from maximus import __version__, about
from maximus.events import AboutReport, AboutState, parse_command
from maximus.server.bus import EventBus
from tests.conftest import FakeProvider, collect, types_of

REPO = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------- the version numbers


def test_every_manifest_in_this_checkout_is_read() -> None:
    """Measured against this repository: all four manifests, all four versions.

    This is a test of the *reader*, not a rule that the four must agree — the panel exists to show
    disagreement when it happens. What it must not do is report "no version this build could read"
    about a file that declares one, which is what this file shipped doing: ``Cargo.toml`` carries
    ``version = "0.1.0"`` on its third line and the panel called it unreadable, because the reader
    only knew PEP 621's ``[project]`` table and not cargo's ``[package]``.
    """
    rows = {row["name"]: row for row in about.manifests(about.roots())}
    assert set(rows) == {name for name, _ in about.MANIFESTS}
    unread = {name: row["problem"] for name, row in rows.items() if not row["version"]}
    assert not unread, f"this checkout declares a version in all four: {unread}"
    assert {row["version"] for row in rows.values()} == {__version__}, (
        "the four agree on this checkout today, and `maximus.__version__` is the number the panel "
        "prints first — if they ever stop agreeing, this assertion is the thing to change, and "
        "the panel is what should show the split"
    )


def test_a_manifest_with_no_version_names_the_file_it_could_not_read(tmp_path: Path) -> None:
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "pyproject.toml").write_text(
        '[project]\nname = "maximus-backend"\n', encoding="utf-8"
    )
    rows = {row["name"]: row for row in about.manifests((tmp_path,))}
    assert rows["backend"]["version"] == ""
    assert "no version this build could read" in rows["backend"]["problem"]
    assert rows["backend"]["path"].endswith("pyproject.toml"), (
        "the sentence has to name the file, or 'no version' is indistinguishable from a version "
        "that is empty"
    )


def test_a_manifest_that_is_not_in_the_build_says_that_instead(tmp_path: Path) -> None:
    """A bundle has no `pyproject.toml`. That is a fact about the package, not a failure."""
    rows = about.manifests((tmp_path,))
    assert len(rows) == len(about.MANIFESTS), "the table keeps its rows even when none exist"
    assert {row["problem"] for row in rows} == {"not in this build"}
    assert all(row["version"] == "" for row in rows)


# ---------------------------------------------------------------------------- the date it can name


def _stamp(directory: Path, payload: dict[str, Any]) -> None:
    directory.joinpath(about.BUILD_INFO).write_text(json.dumps(payload), encoding="utf-8")


def test_a_stamp_is_the_only_route_that_names_a_build_date(tmp_path: Path) -> None:
    _stamp(
        tmp_path,
        {
            "built_at": "2026-10-21T03:14:07+02:00",
            "commit": "253bb07",
            "commit_date": "2026-10-20T22:41:00+02:00",
            "commits": 4,
            "dirty": True,
        },
    )
    found = about.source((tmp_path,))
    assert found["origin"] == "build-info"
    assert found["built_at"] == "2026-10-21T03:14:07+02:00"
    assert found["commit"] == "253bb07"
    # The stamp is copied into the bundle, so `dirty` travels with it: a build made from an
    # uncommitted tree has to keep saying so, or the panel would vouch for a commit that does not
    # contain what is running.
    assert found["dirty"] is True


def test_a_stamp_with_a_date_and_no_commit_is_still_a_date(tmp_path: Path) -> None:
    """`package.ps1` writes the stamp even when git did not answer, and the date is the part that
    matters. Dropping the file over a missing commit would cost a bundle its only honest date."""
    _stamp(tmp_path, {"built_at": "2026-10-21T03:14:07+02:00"})
    found = about.source((tmp_path,))
    assert found["origin"] == "build-info"
    assert found["built_at"] == "2026-10-21T03:14:07+02:00"
    assert found["commit"] == ""
    assert found["commits"] == 0


def test_a_corrupt_stamp_is_read_as_no_stamp(tmp_path: Path) -> None:
    tmp_path.joinpath(about.BUILD_INFO).write_text("{ not json", encoding="utf-8")
    found = about.source((tmp_path,))
    assert found["origin"] == "none", "an unreadable stamp is no stamp, and says what it looked for"


def test_a_checkout_names_a_commit_and_refuses_to_call_it_a_build_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        about,
        "_git",
        lambda root: {
            "commit": "abc1234",
            "commit_date": "2026-10-20T22:41:00+02:00",
            "commits": 129,
            "dirty": False,
        },
    )
    found = about.source((tmp_path,))
    assert found["origin"] == "git"
    assert found["built_at"] == "", (
        "a checkout has no build date. Printing the newest commit's date under a 'built' label "
        "would describe the files, not the moment this program was made"
    )
    assert "not a build date" in found["reason"]


def test_a_packaged_build_never_reports_the_repository_it_happens_to_sit_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bundle root may be inside someone's git checkout. That repository is not this build's.

    Without this guard the panel would print that repository's newest commit as the origin of a
    program that was compiled elsewhere — a date about where someone unzipped a folder, shown as
    the date the software was made.
    """

    def forbidden(root: Path) -> dict[str, Any]:
        msg = "a packaged build must not ask git anything"
        raise AssertionError(msg)

    monkeypatch.setattr(about, "_git", forbidden)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    sidecar = tmp_path / "maximus-backend"
    monkeypatch.setattr(sys, "_MEIPASS", str(sidecar / "_internal"), raising=False)
    monkeypatch.setattr(sys, "executable", str(sidecar / "maximus-backend.exe"))
    assert about.roots() == (sidecar, tmp_path), (
        "the stamp and the notices file are staged at the bundle root, one level above the sidecar"
    )
    found = about.source(about.roots())
    assert found["origin"] == "none"
    assert "reads no git history" in found["reason"]


def test_a_build_with_neither_route_says_what_it_looked_for(tmp_path: Path) -> None:
    found = about.source((tmp_path,))
    assert found["origin"] == "none"
    assert about.BUILD_INFO in found["reason"]
    assert str(tmp_path) in found["reason"]
    assert found["built_at"] == "" and found["commit"] == ""


# --------------------------------------------------------------------------- the licence report


def test_the_panel_shows_the_numbers_the_committed_report_carries() -> None:
    """The report and the panel are one measurement, not two that can drift.

    Read from the real ``LICENSES.md`` in this repository: the counts the panel is handed are
    compared to the same file's machine block, parsed here by hand. A generator that renamed a key
    would leave the panel printing nothing about 400 components, and this is the check that
    notices.
    """
    written = (REPO / about.REPO_REPORT).read_text(encoding="utf-8")
    block = json.loads(written.split("```json\n")[1].split("\n```")[0])
    read = about.licences()
    assert read["problem"] == ""
    assert read["counts"] == block["counts"]
    assert read["generated_at"] == block["generated_at"]
    assert [entry["name"] for entry in read["review"]] == [
        entry["name"] for entry in block["review"]
    ]
    # The reasons behind the unread count, which the panel prints instead of leaving the count bare.
    # A generator that renamed this key would leave the panel with a number and no explanation. The
    # non-emptiness is asked *of the report's own counts*, not of the checkout: measured 2026-11-05,
    # a `cargo metadata` that fills the registry cache makes rust licences readable that a build run
    # could not read, and the same tree's report legitimately went 164 unread → 0. What may never
    # happen in either state: reasons without unread rows, or unread rows with no reason named.
    assert read["unread_reasons"] == block["unread_reasons"]
    unread = int(block["counts"].get("unread", 0))
    assert bool(read["unread_reasons"]) is (unread > 0), (
        f"the report counts {unread} unread rows and names {len(read['unread_reasons'])} reasons — "
        "a bare unread number and reasons that explain nothing are the same defect "
        "in both directions"
    )


def test_a_report_with_no_machine_block_is_named_as_stale_not_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two failures needing different sentences: a missing file, and a file that is stale."""
    stale = tmp_path / about.BUNDLE_REPORT
    stale.write_text("# Third-party notices\n\nno block here\n", encoding="utf-8")
    monkeypatch.setenv(about.REPORT_ENV, str(stale))
    found = about.licences()
    assert found["path"] == str(stale)
    assert "regenerate" in found["problem"]


def test_a_build_with_no_report_names_both_files_it_looked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(about.REPORT_ENV, str(tmp_path / "absent.md"))
    found = about.licences()
    assert found["path"] == ""
    assert about.BUNDLE_REPORT in found["problem"] and about.REPO_REPORT in found["problem"]


def test_the_report_override_is_honoured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The override is how a test, or an installation that keeps its notices elsewhere, points the
    panel at a file. Without it there is no way to exercise the bundle branch at all."""
    report = tmp_path / about.BUNDLE_REPORT
    report.write_text(
        "# notices\n\n```json\n"
        + json.dumps(
            {
                "generated_by": "scripts/license-report.py --notices",
                "generated_at": "2026-10-21T03:01:32+02:00",
                "counts": {
                    "python": 58,
                    "node_tools": 4,
                    "rust": 242,
                    "permissive": 293,
                    "review": 11,
                    "unread": 3,
                },
                "unread_reasons": {"no licence file beside the staged runtime": 3},
                "review": [
                    {
                        "name": "certifi",
                        "version": "2026.7.22",
                        "kind": "python",
                        "licence": "MPL-2.0",
                    }
                ],
            }
        )
        + "\n```\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(about.REPORT_ENV, str(report))
    found = about.licences()
    assert found["problem"] == ""
    assert found["counts"]["rust"] == 242
    assert found["unread_reasons"] == {"no licence file beside the staged runtime": 3}
    # A row with no `note` key — which is what `--notices` writes for the Node half — reads as an
    # empty note rather than as a missing field the panel would have to guess about.
    assert found["review"][0]["note"] == ""


# ------------------------------------------------------------------------------ who made it


def test_the_credits_name_the_person_the_agents_and_the_models() -> None:
    groups = {group for group, _, _ in about.CREDITS}
    assert groups == {"people", "agents", "models"}
    people = {who for group, who, _ in about.CREDITS if group == "people"}
    assert "trx75" in people, "the person the panel credits is named, not described"
    assert all(what.strip() for _, _, what in about.CREDITS)


def test_the_described_state_is_exactly_the_payload_the_window_is_handed() -> None:
    """`describe()` and `AboutState` are one shape written twice, so the pair is pinned.

    A key the panel stops sending would otherwise reach the window as a field that never changes,
    which is the kind of bug a drawer shows as a blank line and nobody reports.
    """
    state = about.describe(datetime.now(UTC))
    model = AboutState.model_validate(state)
    assert set(model.model_dump(mode="json")) == set(AboutState.model_fields)
    assert model.version == __version__
    assert model.source.origin in {"build-info", "git", "none"}
    assert len(model.credits) == len(about.CREDITS)
    assert len(model.manifests) == len(about.MANIFESTS)


# ---------------------------------------------------------------------------- the commands


def test_the_about_commands_carry_no_arguments() -> None:
    """`about.open_report` takes no path, and that is the security property.

    The sidecar answers it by handing a file to the operating system. A command carrying a path
    would put this process in the business of opening whatever a client names, on a socket any
    loopback process holding a token can reach — the same reasoning, and the same test shape, as
    ``help.open``.
    """
    refresh = parse_command({"type": "about.refresh"})
    assert refresh is not None and refresh.model_dump() == {"type": "about.refresh"}
    open_report = parse_command({"type": "about.open_report"})
    assert open_report is not None and open_report.model_dump() == {"type": "about.open_report"}

    assert parse_command({"type": "about.open_report", "path": "C:/Windows"}) is None
    assert parse_command({"type": "about.refreshs"}) is None


def test_the_bus_refuses_to_hold_an_about_frame() -> None:
    """A state frame, so the bus never buffers it however the caller sets ``replay``.

    The frame is a snapshot of files on disk. A window that connected an hour later and were handed
    a stale one would be shown a version and a licence list from a build that is no longer running,
    painted over the ones this process read when it started.
    """
    bus = EventBus(replay_size=8)
    state = AboutState.model_validate(about.describe(datetime.now(UTC)))
    # The caller forgetting is the case the set exists for.
    bus.publish("about.state", state, replay=True)
    assert "about.state" not in types_of(collect(bus))
    # The report handover *is* a moment, and is not in the set: a window that connects later should
    # not be told it just opened a file.
    bus.publish("about.report", AboutReport(handed=True, detail="C:/x/THIRD-PARTY-NOTICES.md"))
    assert "about.report" in types_of(collect(bus))


# ------------------------------------------------------------------- the socket, end to end


def test_the_panel_asks_and_the_process_answers_with_what_it_read(tmp_path: Path) -> None:
    """One round trip over a real socket, against this checkout's real files."""
    from tests.test_server_ws import build_client, open_socket, read_until

    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "session.hello"
        ws.send_json({"type": "about.refresh"})
        frame = read_until(ws, "about.state")

    payload = frame["payload"]
    assert payload["version"] == __version__
    assert payload["source"]["origin"] in {"build-info", "git", "none"}
    assert payload["source"]["reason"], "every origin has to say how it knows"
    assert len(payload["manifests"]) == len(about.MANIFESTS)
    assert payload["licences"]["counts"], "this checkout carries a report with a block"
    unread = int(payload["licences"]["counts"].get("unread", 0))
    assert bool(payload["licences"]["unread_reasons"]) is (unread > 0), (
        f"the wire carried {unread} unread rows and {len(payload['licences']['unread_reasons'])} "
        "reasons — the panel needs a reason per unread row, and no reasons when there is "
        "nothing unread"
    )
    assert [row["group"] for row in payload["credits"]] == ["people", "agents", "models"]


def test_a_report_handover_that_could_not_be_made_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A button that goes quiet is indistinguishable from a click that was dropped."""
    from tests.test_server_ws import build_client, open_socket, read_until

    monkeypatch.setenv(about.REPORT_ENV, str(tmp_path / "absent.md"))
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "about.open_report"})
        frame = read_until(ws, "about.report")
    assert frame["payload"]["handed"] is False
    assert about.BUNDLE_REPORT in frame["payload"]["detail"]


def test_the_handover_is_handed_to_the_same_call_the_help_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The path is chosen by the sidecar, and the operating system call is the help's own.

    ``open_in_browser`` is replaced here rather than run: the real one asks Windows which program
    owns a markdown file, and a test has no business opening windows on the person's desktop. What
    is under test is the wiring — that the report path found by ``about.report_path()`` is the path
    handed over, and that both outcomes reach the socket.
    """
    from tests.test_server_ws import build_client, open_socket, read_until

    report = tmp_path / about.BUNDLE_REPORT
    report.write_text("# notices\n", encoding="utf-8")
    monkeypatch.setenv(about.REPORT_ENV, str(report))

    handed_to: list[Path] = []

    def fake_open(target: Path) -> tuple[bool, str]:
        handed_to.append(target)
        return True, str(target.resolve())

    from maximus import helppages

    monkeypatch.setattr(helppages, "open_in_browser", fake_open)

    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "about.open_report"})
        frame = read_until(ws, "about.report")
    assert handed_to == [report]
    assert frame["payload"]["handed"] is True
    assert frame["payload"]["detail"] == str(report.resolve())
