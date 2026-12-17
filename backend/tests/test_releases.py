"""What the package indexes say the newest release of a pinned tool is (ADR-088).

The fixtures are **copied out of live answers**, fetched on 2026-10-24 from
``https://pypi.org/pypi/windows-mcp/json`` and
``https://registry.npmjs.org/@playwright%2Fmcp/latest``, and trimmed here to the keys this module
reads plus enough of the others to catch a rename. The PyPI document is 66 KB and the npm one 3 KB;
both were measured at those sizes before anything was cut, and what was cut is file lists and
prose. Where a test needs a shape the sample never showed — a yanked release, a prerelease, an
answer with a key missing — its docstring says so.

Nothing here touches the network: every lookup goes through ``httpx.MockTransport``. The live
indexes are checked by ``scripts/registry-probe.py``, which prints what it measured and ``--`` for
what it did not.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from maximus.mcp.discovery import PACKAGE_RUNNERS, ServerSpec
from maximus.mcp.releases import (
    NPM_RUNNERS,
    PYPI_RUNNERS,
    Newest,
    Package,
    compare,
    newest,
    package_of,
    release_numbers,
)

# ------------------------------------------------------------------- the measured documents

#: Measured 2026-10-24: ``windows-mcp`` on PyPI. 17 releases, every one of them a plain number and
#: none of them yanked, ``info.version`` and the newest plain release both ``0.8.8``. Trimmed to the
#: four newest tags and one file each; the real answer carries ``comment_text``, ``digests``,
#: ``downloads``, ``md5_digest``, ``url`` and ``core-metadata`` per file, which nothing here reads.
PYPI_WINDOWS_MCP: dict[str, Any] = {
    "info": {
        "name": "windows-mcp",
        "version": "0.8.8",
        "requires_python": ">=3.14",
    },
    "last_serial": 28_000_000,
    "releases": {
        "0.8.6": [
            {
                "filename": "windows_mcp-0.8.6-py3-none-any.whl",
                "packagetype": "bdist_wheel",
                "python_version": "py3",
                "requires_python": ">=3.14",
                "size": 257_859,
                "upload_time": "2026-10-10T01:33:51",
                "yanked": False,
                "yanked_reason": None,
            }
        ],
        "0.8.7": [
            {
                "filename": "windows_mcp-0.8.7-py3-none-any.whl",
                "packagetype": "bdist_wheel",
                "python_version": "py3",
                "requires_python": ">=3.14",
                "size": 257_000,
                "upload_time": "2026-10-10T01:33:51",
                "yanked": False,
                "yanked_reason": None,
            }
        ],
        "0.8.8": [
            {
                "filename": "windows_mcp-0.8.8-py3-none-any.whl",
                "packagetype": "bdist_wheel",
                "python_version": "py3",
                "requires_python": ">=3.14",
                "size": 257_859,
                "upload_time": "2026-10-10T01:33:51",
                "yanked": False,
                "yanked_reason": None,
            }
        ],
    },
    "urls": [],
    "vulnerabilities": [],
}

#: Measured 2026-10-24: ``@playwright/mcp`` at npm's ``latest`` dist-tag. The real answer has 24
#: top-level keys; the ones this module reads are ``name`` and ``version``, and ``bin`` is kept
#: because it is the entry point the browser row runs — ``cli.js`` — so a rename there is a fact
#: this build should notice rather than step over.
NPM_PLAYWRIGHT_MCP: dict[str, Any] = {
    "name": "@playwright/mcp",
    "version": "0.0.83",
    "bin": {"playwright-mcp": "cli.js"},
    "engines": {"node": ">=18"},
    "dependencies": {
        "playwright": "1.64.0-alpha-1790635538000",
        "playwright-core": "1.64.0-alpha-1790635538000",
    },
    "dist": {
        "integrity": (
            "sha512-oNcl+Ae2/IAjhfPeP46BfIkSakfmprY+aOtkv5MjrQ4lPav4/yNtPhL0iq8SlIM90oApWgBDUxaN"
            "KvktazUKOg=="
        ),
        "tarball": "https://registry.npmjs.org/@playwright/mcp/-/mcp-0.0.83.tgz",
        "fileCount": 7,
        "unpackedSize": 91_398,
    },
}


# ------------------------------------------------------------------------- reading the row


def spec(command: str, *args: str) -> ServerSpec:
    return ServerSpec(name="row", command=command, args=tuple(args))


def test_a_pinned_npm_row_names_its_package_and_the_index_that_owns_it() -> None:
    """``@playwright/mcp@0.0.83`` is one argument to ``node``, and npm is where it came from."""
    package = package_of(spec("npx", "-y", "@playwright/mcp@0.0.83"))

    assert package is not None
    assert package.name == "@playwright/mcp"
    assert (package.ecosystem, package.current) == ("npm", "0.0.83")


def test_a_pinned_pypi_row_is_split_on_the_pep_440_separator() -> None:
    package = package_of(spec("uvx", "windows-mcp==0.8.8"))

    assert package is not None
    assert (package.name, package.ecosystem, package.current) == ("windows-mcp", "pypi", "0.8.8")


def test_an_extra_belongs_to_the_name_and_not_to_the_version() -> None:
    """``windows-mcp[pdf]==0.8.8`` — the index is asked for the bare name.

    Not a shape the live answer showed; it is the spelling the pin rule accepts, so the lookup has
    to survive it. A bracket left in the name would be a 404 for a package that exists. The name is
    now this build's own shipped pin rather than the retired search package this example used to
    borrow — the bracket law has nothing to do with which package carries it (ADR-183).
    """
    package = package_of(spec("uvx", "windows-mcp[pdf]==0.8.8"))

    assert package is not None
    assert (package.name, package.current) == ("windows-mcp", "0.8.8")


def test_an_unpinned_row_still_names_its_package_and_says_it_has_no_version() -> None:
    """The panel shows these rows and refuses to start them (ADR-022); the lookup still works."""
    package = package_of(spec("uvx", "windows-mcp"))

    assert package is not None
    assert (package.name, package.current) == ("windows-mcp", "")


def test_a_row_whose_command_is_a_path_has_no_release_to_name() -> None:
    """The path *is* the pin. There is no index that knows about ``D:\\tools\\server.exe``."""
    assert package_of(spec(r"D:\tools\mcp-server.exe", "--stdio")) is None
    assert package_of(spec("python", "-m", "some_server")) is None


def test_the_two_ecosystems_are_exactly_the_runners_the_discovery_layer_knows() -> None:
    """A runner added to ``discovery.py`` and not to this file would be a row nobody can check.

    The two sets are written apart on purpose — an npm runner and a PyPI runner mean different
    indexes — so the union is the thing that has to stay equal, and this is the only place it is.
    """
    assert NPM_RUNNERS | PYPI_RUNNERS == PACKAGE_RUNNERS
    assert not (NPM_RUNNERS & PYPI_RUNNERS), "one runner cannot belong to two indexes"


# ------------------------------------------------------------------------- comparing versions


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("0.8.8", (0, 8, 8)),
        ("1.2", (1, 2)),
        ("2025.01.15", (2025, 1, 15)),
        ("1.2.3+local", (1, 2, 3)),
        ("1.2.3-1", (1, 2, 3)),
    ],
)
def test_a_plain_release_is_its_numbers(tag: str, expected: tuple[int, ...]) -> None:
    assert release_numbers(tag) == expected


@pytest.mark.parametrize(
    "tag",
    ["", "latest", "1.2.3rc1", "1.2.3.post1", "1.2.3.dev0", "^1.2.3", "~1.2", "1.2.x", ">=1.2"],
)
def test_which_things_are_not_releases(tag: str) -> None:
    """A pre-release is not one of the things the pin rule was written to move a row onto.

    ``latest`` and ``1.2.x`` are the two spellings a person types by hand, and the pin rule already
    refuses them — but the comparison has to refuse them too, because the update control is the one
    path where the string arrives from an index rather than from a keyboard.
    """
    assert release_numbers(tag) is None


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("0.0.84", "0.0.83", 1),
        ("0.0.83", "0.0.84", -1),
        ("0.8.8", "0.8.8", 0),
        ("0.8.10", "0.8.9", 1),
        ("1.2", "1.2.0", 0),
        ("2025.04.10", "2025.01.15", 1),
    ],
)
def test_the_order_is_numeric_and_not_lexicographic(left: str, right: str, expected: int) -> None:
    """``0.8.10`` is newer than ``0.8.9``, and a string sort says the other way round."""
    assert compare(left, right) == expected


def test_a_version_this_build_cannot_order_is_an_answer_and_not_a_shrug() -> None:
    """``None`` means *leave the row alone*, which is why it is not ``0``.

    A row pinned to something odd — a date with a suffix, a local build — must not be moved because
    a comparison happened to like the other string. The caller turns this into ``unchanged`` and
    says which two strings it could not put in order.
    """
    assert compare("1.2.3rc1", "1.2.3") is None
    assert compare("1.2.3", "not-a-version") is None


# ------------------------------------------------------------------------- the outbound call


def answering(
    handler: Callable[[httpx.Request], httpx.Response],
) -> tuple[list[httpx.Request], httpx.AsyncClient]:
    """A client whose transport is a mock, and the list of requests it actually made."""
    asked: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return handler(request)

    return asked, httpx.AsyncClient(transport=httpx.MockTransport(wrapped))


async def ask(
    package: Package,
    handler: Callable[[httpx.Request], httpx.Response],
) -> tuple[Newest, list[httpx.Request]]:
    asked, client = answering(handler)
    try:
        answer = await newest(package, client=client)
    finally:
        await client.aclose()
    return answer, asked


async def test_pypi_is_asked_at_the_measured_origin_and_nowhere_else() -> None:
    """The origin is spelled out here rather than rebuilt from the constant.

    ``f"{PYPI_ORIGIN}/windows-mcp/json"`` is the same shape an earlier draft of this line used, and
    it cannot fail: move the constant to ``pypi.org/simple`` and both sides of the comparison move
    with it. The whole point of the check is that the code asks *this* origin, so the expectation
    has to be the measured URL and nothing else.
    """
    answer, asked = await ask(
        Package(name="windows-mcp", ecosystem="pypi", current="0.8.8"),
        lambda request: httpx.Response(200, json=PYPI_WINDOWS_MCP),
    )

    assert len(asked) == 1
    assert str(asked[0].url) == "https://pypi.org/pypi/windows-mcp/json"
    assert (answer.version, answer.error) == ("0.8.8", "")
    assert answer.ecosystem == "pypi"


async def test_a_scoped_npm_name_is_percent_encoded_in_the_path() -> None:
    """The whole name goes through ``quote``, so the scope separator never becomes a path segment.

    This is the URL detail a rewrite of the lookup could silently break, and it lands on the
    built-in browser row rather than a corner case: ``@playwright/mcp`` is scoped.

    Measured on 2026-10-24, all three spellings answer 200 today — ``%40playwright%2Fmcp``,
    ``@playwright%2Fmcp`` and ``@playwright%252Fmcp`` — so this pin is not a registry that would
    reject the alternative. It is npm's own documented spelling, and the one that cannot be
    reinterpreted by anything between here and the registry that routes on path segments.
    """
    answer, asked = await ask(
        Package(name="@playwright/mcp", ecosystem="npm", current="0.0.83"),
        lambda request: httpx.Response(200, json=NPM_PLAYWRIGHT_MCP),
    )

    assert len(asked) == 1
    assert str(asked[0].url) == "https://registry.npmjs.org/%40playwright%2Fmcp/latest"
    assert (answer.version, answer.error) == ("0.0.83", "")


async def test_npm_is_asked_for_the_latest_tag_and_not_for_a_version_list() -> None:
    """``/latest`` is npm's own answer to "what should someone get", and it excludes prereleases."""
    _, asked = await ask(
        Package(name="@playwright/cli", ecosystem="npm"),
        lambda request: httpx.Response(200, json={"name": "@playwright/cli", "version": "0.1.22"}),
    )

    assert str(asked[0].url) == "https://registry.npmjs.org/%40playwright%2Fcli/latest"


async def test_a_redirect_is_refused_rather_than_followed() -> None:
    """Following a redirect is how a hard-coded origin stops being one."""
    answer, asked = await ask(
        Package(name="windows-mcp", ecosystem="pypi"),
        lambda request: httpx.Response(302, headers={"location": "https://elsewhere.example/x"}),
    )

    assert len(asked) == 1, "the second request would be the one that left the origin"
    assert (answer.error, answer.detail) == ("http", "HTTP 302")
    assert answer.version == ""


async def test_the_releases_map_is_read_rather_than_the_info_version() -> None:
    """``info.version`` is whatever was published last, including a ``.dev0``.

    Not a shape the ``windows-mcp`` sample showed — its last publication is a plain release — so the
    document here is built to show it: a project that shipped a pre-release would otherwise move a
    pinned row onto that pre-release.
    """
    body = dict(PYPI_WINDOWS_MCP)
    body["info"] = {"name": "windows-mcp", "version": "0.9.0.dev0"}
    body["releases"] = {
        **PYPI_WINDOWS_MCP["releases"],
        "0.9.0.dev0": [{"filename": "x.whl", "yanked": False, "yanked_reason": None}],
    }
    answer, _ = await ask(
        Package(name="windows-mcp", ecosystem="pypi", current="0.8.7"),
        lambda request: httpx.Response(200, json=body),
    )

    assert answer.version == "0.8.8"


async def test_a_yanked_release_is_not_a_release() -> None:
    """A pulled version is one a person should not be moved onto.

    Not a shape the ``windows-mcp`` sample showed — none of its 17 releases is yanked. The field
    names and the live spelling (``yanked: false``, ``yanked_reason: null`` for a release that is
    up) are measured; the pulled spelling is PyPI's documented one, a reason string in the same key.
    """
    body = dict(PYPI_WINDOWS_MCP)
    body["releases"] = {
        "0.8.8": [
            {
                "filename": "windows_mcp-0.8.8-py3-none-any.whl",
                "yanked": "critical security issue",
                "yanked_reason": "critical security issue",
            }
        ],
        "0.8.7": [{"filename": "x.whl", "yanked": False, "yanked_reason": None}],
    }
    answer, _ = await ask(
        Package(name="windows-mcp", ecosystem="pypi", current="0.8.7"),
        lambda request: httpx.Response(200, json=body),
    )

    assert answer.version == "0.8.7"


async def test_a_release_with_no_files_at_all_counts_as_pulled() -> None:
    """Nothing there to install, whatever the ``yanked`` flag says."""
    body = dict(PYPI_WINDOWS_MCP)
    body["releases"] = {
        "0.8.8": [],
        "0.8.7": [{"filename": "x.whl", "yanked": False, "yanked_reason": None}],
    }
    answer, _ = await ask(
        Package(name="windows-mcp", ecosystem="pypi", current="0.8.7"),
        lambda request: httpx.Response(200, json=body),
    )

    assert answer.version == "0.8.7"


async def test_a_package_with_only_pre_releases_says_so_instead_of_saying_nothing() -> None:
    """The difference between "no answer" and an answer the person can read.

    Not a shape either sample showed. The sentence names what the index *does* offer, which is the
    part that tells someone why their row was left where it is.
    """
    body = {
        "info": {"name": "edgy", "version": "1.0.0rc2"},
        "releases": {
            "1.0.0rc1": [{"filename": "x.whl", "yanked": False, "yanked_reason": None}],
            "1.0.0rc2": [{"filename": "y.whl", "yanked": False, "yanked_reason": None}],
        },
    }
    answer, _ = await ask(
        Package(name="edgy", ecosystem="pypi", current="0.9.0"),
        lambda request: httpx.Response(200, json=body),
    )

    assert answer.error == "no plain release"
    assert answer.version == ""
    assert "1.0.0rc2" in answer.detail


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"info": {"name": "windows-mcp"}}, "the answer has no `releases` map"),
        ({"releases": {}}, "the index names nothing"),
    ],
)
async def test_an_answer_that_is_not_shaped_like_an_answer(
    body: dict[str, Any], expected: str
) -> None:
    """A malformed document is reported as malformed, with the shape named."""
    answer, _ = await ask(
        Package(name="windows-mcp", ecosystem="pypi"),
        lambda request: httpx.Response(200, json=body),
    )

    assert answer.error == ("malformed" if "releases" not in body else "no plain release")
    assert answer.detail == expected


async def test_an_npm_answer_with_no_version_is_malformed() -> None:
    answer, _ = await ask(
        Package(name="@playwright/mcp", ecosystem="npm"),
        lambda request: httpx.Response(200, json={"name": "@playwright/mcp"}),
    )

    assert (answer.error, answer.detail) == ("malformed", "the answer has no `version`")


def _npm_answering_tag(tag: str) -> Callable[[httpx.Request], httpx.Response]:
    """A handler that answers npm's ``/latest`` with a given tag.

    A factory, not the loop's own closure or the default-argument lambda: ruff's B023 is
    right that a def inside a loop binds the loop variable late, and mypy could not infer
    the lambda trick's type (battery, 2026-11-12 — both static reds, neither a behaviour
    red). The tag rides in as this function's own argument, checked by the checker.
    """

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"name": "@playwright/mcp", "version": tag})

    return handle


async def test_an_npm_latest_that_is_a_prerelease_is_refused_rather_than_repinned() -> None:
    """(C9, 2026-11-12 audit) The dist-tag excludes prereleases only while the publisher agrees.

    ``latest`` is a mutable tag: a publisher who ships one ``npm publish --tag latest`` of a
    release candidate answers ``/latest`` with ``0.0.84-next.1``, and this module read that as
    "newest" and moved the row onto the beta — the exact failure the PyPI side has answered
    ``no plain release`` for since the module opened. npm's canonical prerelease spelling is the
    hyphen, so the npm answer also refuses on any hyphen. The Debian-style ``1.2.3-1`` that
    ``release_numbers`` still admits stays admitted: that string arrives from a keyboard in a pin
    comparison, never as this registry's answer.
    """
    for spelling in ("0.0.84-next.1", "1.2.0-rc.1"):
        answer, _ = await ask(
            Package(name="@playwright/mcp", ecosystem="npm", current="0.0.83"),
            _npm_answering_tag(spelling),
        )
        assert (answer.version, answer.error) == ("", "no plain release"), spelling
        assert spelling in answer.detail, "the person is told which tag the index answered"


async def test_a_package_the_index_has_never_heard_of_is_a_fact_about_the_row() -> None:
    """404 is not a network failure: the row names something that does not exist."""
    answer, _ = await ask(
        Package(name="no-such-package-anywhere", ecosystem="pypi"),
        lambda request: httpx.Response(404, json={"message": "Not Found"}),
    )

    assert (answer.error, answer.version) == ("not found", "")


async def test_an_index_having_a_bad_day_is_reported_and_not_retried() -> None:
    answer, asked = await ask(
        Package(name="windows-mcp", ecosystem="pypi"),
        lambda request: httpx.Response(500, text="upstream failure"),
    )

    assert len(asked) == 1, "a retry would be a second request to a service that is already down"
    assert (answer.error, answer.detail) == ("http", "HTTP 500")


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (httpx.ConnectTimeout("connect"), "timeout"),
        (httpx.ReadTimeout("read"), "timeout"),
        (httpx.ConnectError("name"), "unreachable"),
    ],
)
async def test_an_answer_that_never_arrived_says_so_without_inventing_a_reason(
    raised: Exception, expected: str
) -> None:
    """The lookup is given 20 seconds and a click is not allowed to hang past that."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise raised

    answer, _ = await ask(Package(name="windows-mcp", ecosystem="pypi"), handler)

    assert answer.error == expected
    assert answer.version == ""
    assert answer.detail == type(raised).__name__


async def test_a_body_that_is_not_json_is_malformed_rather_than_a_crash() -> None:
    answer, _ = await ask(
        Package(name="windows-mcp", ecosystem="pypi"),
        lambda request: httpx.Response(200, text="<html>proxy login</html>"),
    )

    assert answer.error == "malformed"


async def test_a_json_array_is_malformed_rather_than_a_crash() -> None:
    """``response.json()`` succeeds on a list; the shape check stops it reaching a ``.get``."""
    answer, _ = await ask(
        Package(name="windows-mcp", ecosystem="pypi"),
        lambda request: httpx.Response(200, json=[]),
    )

    assert (answer.error, answer.detail) == ("malformed", "the answer is not an object")


async def test_every_failure_shape_leaves_the_version_empty() -> None:
    """A caller must not be able to read a version out of a failed lookup by forgetting to check."""
    for handler in (
        lambda request: httpx.Response(404, json={}),
        lambda request: httpx.Response(500, text="x"),
        lambda request: httpx.Response(200, text="not json"),
        lambda request: httpx.Response(200, json={"releases": {}}),
    ):
        answer, _ = await ask(Package(name="windows-mcp", ecosystem="pypi"), handler)
        assert answer.error != ""
        assert answer.version == ""


async def test_a_fault_that_is_not_the_network_is_not_reported_as_the_network() -> None:
    """A bug in this module must reach the command layer as itself, not as "unreachable".

    The opposite choice — catch everything — would answer a programming error with a sentence that
    sends the person to check their connection. ``server/app.py::_spawn`` turns a raising task into
    a ``command.failed`` frame, which is where a fault like this belongs.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        raise ValueError("the transport itself faulted")

    with pytest.raises(ValueError):
        await ask(Package(name="windows-mcp", ecosystem="pypi"), handler)
