"""What the package index says the newest release of a pinned tool is (ADR-088).

The panel's *update* control asks one question — is the version this row runs the newest release
that exists? — and the answer comes from the **package index**, not from the public MCP registry
that ``mcp/catalog.py`` searches. That is the load-bearing choice in this file, and it is worth
the paragraph: the pin this build enforces (ADR-022) is a *package* pin — ``windows-mcp==0.8.8``
is an argument to ``uvx``, and ``@playwright/mcp@0.0.83`` is an argument to ``node`` — so the only
index that can say whether that pin is current is the one the runner would fetch from. The MCP
registry answers a different question ("is there a server called windows-mcp, and what does its
metadata say"), and its version field is the publisher's claim about a *server*, which for
``windows-mcp`` is not even the same number: the package is 0.8.8 and the server it starts reports
itself as 4.1.3 (measured 2026-10-21, same pin, same 21 tool names).

Two hosts, both constants, both measured on 2026-10-24:

* **PyPI** — ``GET https://pypi.org/pypi/<name>/json``. For ``windows-mcp`` the answer is
  ``info.version = 0.8.8`` and the newest plain release in ``releases`` is ``0.8.8`` (the search
  package that used to ride this host was measured the same way at ``0.3.2`` and left with ADR-183).
  The ``releases`` map is what gets read rather
  than ``info.version``, because ``info.version`` is whatever the project published last and a
  project that ships a ``.dev0`` would move a pinned row onto it.
* **npm** — ``GET https://registry.npmjs.org/<name>/latest``, with the scope's slash percent-encoded
  (``@playwright%2Fmcp`` answers; a literal slash in the path does not, which is what the
  ``quote`` below is for). Measured: ``@playwright/mcp`` → ``0.0.83``, ``@playwright/cli`` →
  ``0.1.22``. The ``latest`` *dist-tag* is read rather than the version list, because that tag is
  npm's own answer to "what should someone get" — but "it excludes prereleases by convention" is a
  publisher habit, not a registry guarantee, and a tag aimed at a beta would otherwise repin a row
  onto it. ``_newest_npm`` filters the answer itself.

Redirects are refused rather than followed, for the same reason ``catalog.py`` refuses them: a
redirect is how a constant origin stops being one. Nothing here is a permission. A version is a
name — it says a tarball exists at that digest — and the tools whatever version advertises stay
unclassified until each name has been classified by hand (``mcp/registry.py``).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from .discovery import ServerSpec, package_spec_of, runner_of

log = logging.getLogger("maximus.mcp")

#: The only two hosts this module will contact, and the only paths on them. Not configurable: the
#: alternative is a setting that points this process at whatever address a person types, on a
#: machine where nothing else guards the outbound side (the loopback guard is inbound only).
PYPI_ORIGIN = "https://pypi.org/pypi"
NPM_ORIGIN = "https://registry.npmjs.org"

#: A version lookup is one small document, not a search over 300 entries: measured on 2026-10-24,
#: both indexes answered in well under a second from this machine. The budget is generous anyway,
#: because the person is waiting on a click and a package index that is having a bad day should
#: produce a sentence rather than a spinner that never stops.
LOOKUP_TIMEOUT_S = 20.0
CONNECT_TIMEOUT_S = 5.0

#: Which runner means which index. These two are exactly ``discovery.PACKAGE_RUNNERS`` split by
#: ecosystem — a test pins that, because a runner added to one file and not this one would be a
#: row whose version nobody can check.
NPM_RUNNERS = frozenset({"npx", "npm", "pnpm", "yarn", "dlx", "bunx"})
PYPI_RUNNERS = frozenset({"uvx", "pipx"})


@dataclass(frozen=True)
class Package:
    """One row's package, as an index would be told to fetch it.

    ``name`` is the bare package name with no version on it, which is what both index URLs want;
    ``current`` is the exact version the row is pinned to, or ``""`` when it is pinned to nothing
    (a row that has never been through the pin rule, which the panel shows and refuses to update).
    """

    name: str
    ecosystem: str
    current: str = ""


def package_of(spec: ServerSpec) -> Package | None:
    """The package this row asks a runner to fetch, and which index owns it.

    ``None`` means there is nothing to check: the command is an executable path or a script, not a
    package runner, so the row is pinned by being a path (ADR-022) and no index knows about it.
    """
    runner = runner_of(spec)
    if runner is None:
        return None
    raw = package_spec_of(spec)
    if raw is None:
        return None
    if runner in PYPI_RUNNERS:
        # PEP 440's spelling. The bracket is an extra (`name[pdf]==1.2`), which belongs to the name
        # the index is asked for but not to the version.
        stem, separator, tag = raw.partition("==")
        if not separator:
            return Package(name=stem.split("[", 1)[0], ecosystem="pypi")
        return Package(name=stem.split("[", 1)[0], ecosystem="pypi", current=tag.split("[", 1)[0])
    # npm's spelling, including a scoped name where the first `@` is part of the name.
    at = raw.rfind("@")
    if at <= 0:
        return Package(name=raw, ecosystem="npm")
    return Package(name=raw[:at], ecosystem="npm", current=raw[at + 1 :])


@dataclass(frozen=True)
class Newest:
    """One index's answer about one package.

    ``version`` is empty whenever ``error`` is not, so a caller cannot read a version out of a
    failed lookup by forgetting to check. The error words are the same shapes ``catalog.py`` uses —
    ``timeout``, ``unreachable``, ``http``, ``malformed`` — plus ``not found`` for a package the
    index has never heard of, which is a fact about the row rather than about the network.
    """

    package: str
    ecosystem: str
    version: str = ""
    error: str = ""
    detail: str = ""
    took_ms: float = 0.0


def release_numbers(tag: str) -> tuple[int, ...] | None:
    """The numeric components of a plain release tag, or ``None`` when it is not a plain one.

    ``0.8.8`` → ``(0, 8, 8)``. ``1.2.3rc1``, ``1.2.3.post1``, ``1.2.3.dev0`` and anything with a
    range character are ``None``: this module compares releases, and a pre-release is not one of
    the things the pin rule was written to move a row onto.

    The hyphen cut is a deliberate concession, pinned by test since before this note: PyPI's
    ``1.2.3-1`` Debian revision suffix is cut and the remaining number compares as a plain
    release. The same cut makes npm's ``1.2.0-rc.1`` prerelease spelling *look* plain, which is
    why ``_newest_npm`` refuses a hyphenated answer itself instead of trusting this filter.
    """
    if not tag or any(character in tag for character in "^~*<>|"):
        return None
    parts = tag.split("+", 1)[0].split("-", 1)[0].split(".")
    if not parts or any(not part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def compare(left: str, right: str) -> int | None:
    """``1`` if ``left`` is a newer release than ``right``, ``-1`` older, ``0`` the same.

    ``None`` means "not comparable", and that is an answer rather than a shrug: a row pinned to a
    version this build cannot order against the index's newest must be *left alone* and told so,
    not moved because a sort happened to like the other string.
    """
    a, b = release_numbers(left), release_numbers(right)
    if a is None or b is None:
        return None
    width = max(len(a), len(b))
    a += (0,) * (width - len(a))
    b += (0,) * (width - len(b))
    return (a > b) - (a < b)


def _is_plain_release(tag: str) -> bool:
    return release_numbers(tag) is not None


def _yanked(files: Any) -> bool:
    """Whether every file of one release says it was pulled.

    Measured on 2026-10-24 against ``pypi.org/pypi/windows-mcp/json``: a release that is up answers
    ``yanked: false`` with ``yanked_reason: null``, and PyPI's documented spelling for a pulled one
    is a reason string in the same key. Both are read, because the flag is a string in one case and
    a boolean in the other. A release with no files at all counts as pulled: nothing there to
    install.
    """
    if not isinstance(files, list) or not files:
        return True
    return all(
        isinstance(file, Mapping) and bool(file.get("yanked") or file.get("yanked_reason"))
        for file in files
    )


def _newest_pypi(body: Mapping[str, Any]) -> tuple[str, str, str]:
    """``(version, error, detail)`` out of one PyPI project document."""
    releases = body.get("releases")
    if not isinstance(releases, Mapping):
        return "", "malformed", "the answer has no `releases` map"
    plain = [tag for tag in releases if isinstance(tag, str) and _is_plain_release(tag)]
    live = [tag for tag in plain if not _yanked(releases[tag])]
    if not live:
        # The package exists and has releases; it just has none this build would move a pin onto.
        # Saying which the index does name is the difference between "no answer" and an answer the
        # person can read.
        named = sorted(releases, reverse=True)[:1] if plain or releases else []
        return (
            "",
            "no plain release",
            f"the index names {', '.join(str(tag) for tag in named) or 'nothing'}",
        )
    best = max(live, key=lambda tag: release_numbers(tag) or ())
    return best, "", ""


def _newest_npm(body: Mapping[str, Any]) -> tuple[str, str, str]:
    """``(version, error, detail)`` out of one npm ``latest`` document.

    The tag is filtered here, not only trusted (ADR-179 audit). npm spells a prerelease with a
    hyphen after the numbers (``0.0.84-next.1``), and ``release_numbers`` above deliberately cuts
    the hyphen suffix off - that concession is pinned for PyPI's ``1.2.3-1`` Debian revisions -
    so a ``latest`` aimed at a beta would pass the plain-release test and silently repin the row
    onto it. A hyphen in the answer is refused with the same ``no plain release`` sentence the
    PyPI side already speaks.
    """
    version = body.get("version")
    if not isinstance(version, str) or not version:
        return "", "malformed", "the answer has no `version`"
    if not _is_plain_release(version) or "-" in version:
        return "", "no plain release", f"the `latest` tag points at {version!r}"
    return version, "", ""


async def newest(
    package: Package,
    *,
    client: httpx.AsyncClient | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Newest:
    """Ask the index that owns ``package`` what its newest release is.

    Every network and parse failure comes back as an ``error`` with the exception's name in
    ``detail``, because the panel has to answer a click with a sentence either way. A fault that is
    not httpx's own is deliberately *not* caught: reporting a bug in this module as "unreachable"
    would send someone to check their network, and the command layer already turns a raising task
    into a ``command.failed`` frame that says what actually happened.
    """
    started = clock()
    borrowed = client is not None
    own = client or httpx.AsyncClient(
        timeout=httpx.Timeout(LOOKUP_TIMEOUT_S, connect=CONNECT_TIMEOUT_S, write=10.0),
        headers={"accept": "application/json"},
        follow_redirects=False,
    )
    origin, path = (
        (PYPI_ORIGIN, f"/{quote(package.name, safe='')}/json")
        if package.ecosystem == "pypi"
        else (NPM_ORIGIN, f"/{quote(package.name, safe='')}/latest")
    )
    try:
        response = await own.get(f"{origin}{path}")
    except httpx.TimeoutException as exc:
        return _failed(package, "timeout", type(exc).__name__, started, clock)
    except httpx.HTTPError as exc:
        return _failed(package, "unreachable", type(exc).__name__, started, clock)
    finally:
        if not borrowed:
            await own.aclose()

    if response.status_code == 404:
        return _failed(package, "not found", "the index has no such package", started, clock)
    if response.status_code != 200:
        return _failed(package, "http", f"HTTP {response.status_code}", started, clock)
    try:
        body = response.json()
    except ValueError as exc:
        return _failed(package, "malformed", type(exc).__name__, started, clock)
    if not isinstance(body, Mapping):
        return _failed(package, "malformed", "the answer is not an object", started, clock)

    version, error, detail = (
        _newest_pypi(body) if package.ecosystem == "pypi" else _newest_npm(body)
    )
    if error:
        return _failed(package, error, detail, started, clock)
    return Newest(
        package=package.name,
        ecosystem=package.ecosystem,
        version=version,
        took_ms=round((clock() - started) * 1000.0, 1),
    )


def _failed(
    package: Package,
    error: str,
    detail: str,
    started: float,
    clock: Callable[[], float],
) -> Newest:
    log.warning("mcp releases: %s for %s (%s)", error, package.name, detail)
    return Newest(
        package=package.name,
        ecosystem=package.ecosystem,
        error=error,
        detail=detail,
        took_ms=round((clock() - started) * 1000.0, 1),
    )
