#!/usr/bin/env python
"""Build the settings page of the help site, and check the rest of the site against the code.

Why generated: the settings reference has to agree with ``SettingsService.describe()`` and with
``settings_help.HELP``, and the only way to be sure of that is to write it from those two sources
instead of by hand. A hand-copied reference drifts the moment a setting is added, and the drift is
invisible — the page still reads well, it just describes a program that no longer exists.

Why it also *checks* the hand-written pages: the prose pages are written by a person and read by a
person, and that is right. What can be measured is whether they still point at things that exist —
every link to another page, the place inside that page the link asked for, and every setting path
they name in ``<code>``. Those checks are the difference between a help site and a help site that
quietly grew a broken link.

Run it under the backend's own environment, because it imports the settings service:

    uv run --project backend python scripts/help-site.py

It writes ``help/settings.html`` and prints one line per page. Nothing is downloaded, nothing is
fetched, and no user data is read: the settings are described from a config loaded out of a throwaway
directory, so the page shows the shipped defaults and never this machine's keys.
"""

from __future__ import annotations

import html
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from maximus.agent.runtime import TurnRuntime
from maximus.config import AppConfig, load_config
from maximus.server.bus import EventBus
from maximus.settings import SettingsService, accepts_none
from maximus.settings_help import HELP
from maximus.voice.whisper import KNOWN_MODELS

ROOT = Path(__file__).resolve().parents[1]
HELP_DIR = ROOT / "help"
GENERATED_PAGE = "settings.html"

#: The groups, in the order a reader should meet them, with the sentence that introduces each.
#: The key is the first segment of a setting path; a path whose group is not listed here still gets
#: a section — under its own name, at the end — because a setting that vanishes from the reference is
#: worse than a section that is out of order.
GROUPS: tuple[tuple[str, str, str], ...] = (
    (
        "llm",
        "The engine that answers",
        "Which program writes the replies, where it runs, and what it is allowed to spend. "
        "The choice here decides what leaves this computer: a local engine keeps the conversation "
        "at home, a cloud engine sends it to that company.",
    ),
    (
        "voice",
        "Hearing and speaking",
        "The microphone, the words that wake the assistant, how speech is turned into text, and "
        "which voice reads the answer back. Most of these take effect on the next start, because "
        "the microphone and the model are opened when the process starts.",
    ),
    (
        "memory",
        "What it remembers about you",
        "The notes the assistant keeps, how many of them are read back into each answer, and "
        "whether it may write one while you are talking to it.",
    ),
    (
        "clock",
        "The time it thinks it is",
        "The zone this program reads its own clock in, and whether to add an hour for summer time. "
        "Nothing here changes what the operating system calls local time — it decides which hour a "
        "schedule is armed for and which hour a timestamp is shown in.",
    ),
    (
        "dream",
        "The overnight consolidation pass",
        "The job that reads the conversations of the past days, pulls out what is worth keeping, "
        "and proposes it. Nothing is written by that job unless you say it may.",
    ),
    (
        "jobs",
        "Scheduled jobs",
        "Standing instructions the assistant runs on a schedule — a summary each morning, a check "
        "each Friday — with the same idle and catch-up rules the consolidation pass uses.",
    ),
    (
        "skills",
        "Skills: standing instructions you wrote",
        "Short instructions kept in files and read into every answer, and the limits on how much of "
        "them may be read and how a suggestion is drafted.",
    ),
    (
        "mcp",
        "Tool servers",
        "The programs that give the model hands — a browser, a shell, a filesystem — and the limits "
        "on how long they may take and how much they may send back.",
    ),
    (
        "browser",
        "The browser it drives",
        "Which browser the tool server starts, whether it gets a window you can watch, and where "
        "the files it downloads go.",
    ),
    (
        "shell",
        "The command console",
        "Whether the model may run commands at all, which shell it uses, where it starts, and how "
        "long and how loud one command is allowed to be.",
    ),
    (
        "permissions",
        "What a tool may do without asking",
        "The rules written by name. Everything not named is decided per call, in the window, by you "
        "— and the timeout is how long the assistant waits before it takes silence for a no.",
    ),
    (
        "session",
        "Windows on this screen",
        "One switch over both kinds of window this program can make: a command console and a "
        "browser page. It decides the next command and the next browser launch, not a running one.",
    ),
    (
        "system_prompt",
        "The instructions every answer starts from",
        "A single block of text placed in front of every conversation. Empty means the built-in "
        "instructions, which are written for a voice conversation and are worth reading before "
        "replacing.",
    ),
    (
        "server",
        "The local server this window talks to",
        "The address, the port and the intervals. Almost nothing here should be changed: these are "
        "the plumbing of this installation, and two of them cannot be changed from a settings patch "
        "at all.",
    ),
    (
        "paths",
        "Where the files live",
        "The one directory this program writes to. Everything else — the conversation log, the "
        "memory, the settings, the models — hangs underneath it.",
    ),
    (
        "logging",
        "The log",
        "How much this program writes about itself, and where. The log is the first thing worth "
        "opening when something does not happen.",
    ),
)

#: How a row's status is stated in one badge. The three states are the three the panel uses, and a
#: row that gets no badge changes on the next turn with no further ceremony.
LIVE_LABEL = "changes on the next turn"
RESTART_LABEL = "takes effect at the next start"
REFUSED_LABEL = "not changeable here"


#: The bar every page of the site carries, in the order a reader is expected to want them. The
#: hand-written pages spell the same bar out; this is the copy the generated page uses, and
#: ``check_links`` is what keeps the two from drifting apart.
NAV: tuple[tuple[str, str], ...] = (
    ("index.html", "Overview"),
    ("engine.html", "Engine"),
    ("voice.html", "Voice"),
    ("memory.html", "Memory"),
    ("history.html", "History"),
    ("dream.html", "Dream"),
    ("documents.html", "Documents"),
    ("map.html", "Map"),
    ("jobs.html", "Jobs"),
    ("skills.html", "Skills"),
    ("tools.html", "Tools"),
    ("privacy.html", "Privacy"),
    ("settings.html", "Every setting"),
    ("about.html", "About"),
    ("troubleshooting.html", "Troubleshooting"),
)


def nav_html(current: str) -> str:
    links = []
    for href, label in NAV:
        marker = ' aria-current="page"' if href == current else ""
        links.append(f'<a href="{href}"{marker}>{label}</a>')
    return '<nav class="sitenav"><b>Maximus help</b><div>' + "".join(links) + "</div></nav>"


def describe_rows() -> list[dict[str, Any]]:
    """Every setting, as the service describes it, from a config nobody has edited.

    A throwaway directory rather than this machine's data directory: the reference documents the
    shipped defaults, and a page that printed a real API key because someone's ``settings.json``
    happened to be in the way would be the exact leak the settings panel goes out of its way to
    prevent.
    """
    work = Path(tempfile.mkdtemp(prefix="maximus-help-site-"))
    config = load_config(work / "absent.toml", env={})
    service = SettingsService(
        config,
        TurnRuntime(None, EventBus(replay_size=64)),  # type: ignore[arg-type]
        overlay_path=work / "settings.json",
    )
    return [row.model_dump(mode="json") for row in service.describe()]


def _deref(node: dict[str, Any], root_schema: dict[str, Any]) -> dict[str, Any]:
    reference = node.get("$ref")
    if not isinstance(reference, str) or not reference.startswith("#/$defs/"):
        return node
    name = reference.removeprefix("#/$defs/")
    found = root_schema.get("$defs", {}).get(name)
    return found if isinstance(found, dict) else node


def schema_for(path: str, root_schema: dict[str, Any]) -> dict[str, Any]:
    """The JSON-schema fragment for one dotted path, or ``{}`` when the path is not in the schema.

    The bounds are read from here rather than written into the help text, because a number copied
    into prose is a number that can disagree with the code that enforces it.
    """
    node: Any = root_schema
    for segment in path.split("."):
        node = _deref(node, root_schema)
        properties = node.get("properties") if isinstance(node, dict) else None
        if not isinstance(properties, dict) or segment not in properties:
            return {}
        node = properties[segment]
    return _deref(node, root_schema) if isinstance(node, dict) else {}


def bounds_of(fragment: dict[str, Any]) -> list[str]:
    """The limits the schema states, as short phrases. Empty when the schema states none."""
    found: list[str] = []
    for key, template in (
        ("minimum", "at least {value}"),
        ("maximum", "at most {value}"),
        ("exclusiveMinimum", "more than {value}"),
        ("exclusiveMaximum", "less than {value}"),
        ("minLength", "at least {value} characters"),
        ("maxLength", "at most {value} characters"),
        ("minItems", "at least {value} entries"),
        ("maxItems", "at most {value} entries"),
    ):
        if key in fragment:
            found.append(template.format(value=fragment[key]))
    pattern = fragment.get("pattern")
    if isinstance(pattern, str) and pattern:
        found.append(f"written as <code>{html.escape(pattern)}</code>")
    return found


#: A value the settings service reports as *this machine's* answer, where the help page has to print
#: the rule instead. The page ships inside the package and is read on another computer: printing the
#: folder of whoever generated it would send a stranger's path to a stranger's screen.
SHIPPED_DEFAULTS: dict[str, str] = {"paths.data_dir": "%LOCALAPPDATA%\\Maximus"}

#: Option notes that describe *whose* machine generated the page rather than the setting. The Whisper
#: sizes are the only ones that answer today, and they answer with what the disk held at generation
#: time: "on this machine" here, "not downloaded (~1.5 GB)" on the computer the package is unpacked
#: onto. The page ships inside the package, so it prints the one number that does not move — the weight
#: of each size, from the same table the panel reads. Which sizes a given machine has stays the
#: panel's answer, asked on the machine that asks it.
STATIC_NOTES: dict[str, dict[str, str]] = {"voice.whisper_model": dict(KNOWN_MODELS)}


def value_text(row: dict[str, Any]) -> str:
    """The default, spelled the way a reader would type it back."""
    if row["secret"]:
        return "a secret — never shown, never written into this page"
    path = str(row["path"])
    if path in SHIPPED_DEFAULTS:
        shipped = html.escape(SHIPPED_DEFAULTS[path])
        return f"<code>{shipped}</code> (this machine's own answer differs)"
    value = row["value"]
    if value is None:
        return "unset"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, (list, tuple)):
        if not value:
            return "nothing in the list"
        return " · ".join(html.escape(str(item)) for item in value)
    if isinstance(value, dict):
        return "nothing in the list" if not value else html.escape(", ".join(sorted(value)))
    if isinstance(value, str):
        if value:
            return f"<code>{html.escape(value)}</code>"
        # An optional path is described to the panel as the empty string when it is unset — the wire
        # drops a None field, and the row has to be able to say "not set" rather than "not reported".
        # This page is describing the schema, not the frame, and the honest sentence about
        # ``llm.top_p`` or ``logging.file`` is that they are unset: the engine decides, or the data
        # directory is used. Only a row that is not optional is honestly described as an empty value.
        return "unset" if accepts_none(path) else "empty"
    return html.escape(str(value))


def render_row(row: dict[str, Any], root_schema: dict[str, Any]) -> str:
    path = str(row["path"])
    badges: list[str] = []
    if not row["patchable"]:
        badges.append(REFUSED_LABEL)
    elif not row["live"]:
        badges.append(RESTART_LABEL)
    else:
        badges.append(LIVE_LABEL)
    if row["secret"]:
        badges.append("a credential")

    parts = [f'<dt><code>{html.escape(path)}</code>']
    for badge in badges:
        parts.append(f'<span class="badge">{badge}</span>')
    parts.append("</dt>")

    sentence = row.get("help") or HELP.get(path, "")
    if not sentence:
        # The visible signal that the entry is missing, rather than a silent blank line: a setting
        # with no sentence is a setting nobody has explained yet, and that should look like it.
        sentence = '<span class="missing">No description was written for this one.</span>'
    body = [f'<dd><p class="why">{sentence}</p>']

    facts = [f"default: {value_text(row)}"]
    bounds = bounds_of(schema_for(path, root_schema))
    if bounds:
        facts.append(" · ".join(bounds))
    if row.get("restart_reason"):
        facts.append(html.escape(str(row["restart_reason"])))
    if path in STATIC_NOTES:
        facts.append("which of these this machine has is shown on the row in the window")
    body.append(f'<p class="facts">{" · ".join(facts)}</p>')

    options = row.get("options") or []
    notes = STATIC_NOTES.get(path, row.get("option_notes") or {})
    if options:
        body.append('<ul class="options">')
        for option in options:
            note = notes.get(str(option), "")
            body.append(
                f"<li><code>{html.escape(str(option))}</code>"
                + (f" — {html.escape(str(note))}" if note else "")
                + "</li>"
            )
        body.append("</ul>")
    body.append("</dd>")
    return "".join(parts) + "".join(body)


def render_page(rows: list[dict[str, Any]], root_schema: dict[str, Any]) -> str:
    by_group: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_group.setdefault(str(row["path"]).split(".")[0], []).append(row)

    ordered = [key for key, _, _ in GROUPS if key in by_group]
    ordered += sorted(key for key in by_group if key not in ordered)

    out: list[str] = [
        "<!doctype html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>Maximus — every setting</title>",
        '<link rel="stylesheet" href="help.css">',
        # Inlined rather than a file: the pages are opened from disk, and a missing favicon is a 404
        # in the console of the one page someone opens when something is already going wrong.
        '<link rel="icon" href="data:image/svg+xml,'
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'>"
        "<circle cx='8' cy='8' r='6' fill='%2314625d'/></svg>\">",
        "</head>",
        "<body>",
        nav_html(GENERATED_PAGE),
        '<main class="prose" id="page">',
        '<p class="eyebrow">reference</p>',
        "<h1>Every setting</h1>",
        f"<p class=\"lede\">All {len(rows)} settings this build offers, in the order the panels "
        "group them. Each one says what it changes, what changing it costs, and when the change "
        'lands. <a href="#generated">How this page is made</a>.</p>',
        '<p class="filter"><label for="filter">Find a setting</label>'
        '<input id="filter" type="search" placeholder="microphone, temperature, timeout…" '
        'autocomplete="off">'
        '<output id="filter-count" aria-live="polite"></output></p>',
        '<nav class="toc" aria-label="settings groups">',
    ]
    for key in ordered:
        title = next((name for name, group, _ in GROUPS if group == key), key.replace("_", " "))
        out.append(f'<a href="#{key}">{title}</a>')
    out.append("</nav>")

    for key in ordered:
        title, intro = next(
            ((name, text) for name, group, text in GROUPS if group == key),
            (key.replace("_", " "), ""),
        )
        group_rows = by_group[key]
        label = "setting" if len(group_rows) == 1 else "settings"
        out.append(f'<section id="{key}" data-group="{key}">')
        out.append(f"<h2>{html.escape(title)}</h2>")
        if intro:
            out.append(f"<p>{intro}</p>")
        out.append(f'<p class="count">{len(group_rows)} {label}</p>')
        out.append('<dl class="settings">')
        for row in group_rows:
            out.append(render_row(row, root_schema))
        out.append("</dl>")
        out.append("</section>")

    out.append(
        '<section id="generated"><h2>How this page is made</h2>'
        "<p>This page is not written by hand. <code>scripts/help-site.py</code> asks the running "
        "settings service for every setting it knows, and prints what it answers: the default, the "
        "accepted values, the limits the code enforces, and the sentence that the info bubble on "
        "that row in the window shows you. That is why the wording here matches the wording in the "
        "application exactly — there is one copy of it, in the program.</p>"
        "<p>Two things are deliberately not printed here. A credential is never shown, only that "
        "one is set. And a value that is waiting for a start is shown as the value the program is "
        "running with, with the staged one marked in the window — this page describes the settings, "
        "not this installation.</p>"
        "</section>"
    )
    out.append("</main>")
    out.append(
        "<footer>This help is the one that shipped with this copy of Maximus: it opens from the "
        "application's own folder, with no network and nothing to install. If the words here and "
        "the buttons on the screen disagree, the screen is right and this page is out of date.</footer>"
    )
    out.append('<script src="help.js"></script>')
    out.append("</body></html>")
    return "\n".join(out)


# ------------------------------------------------------------------------ the checks


def check_links(pages: dict[str, str]) -> list[str]:
    """Every internal link in every page, resolved. A broken one is a dead end in a manual."""
    problems: list[str] = []
    for name, text in pages.items():
        for match in re.finditer(r'<a\b[^>]*\bhref="([^"]+)"', text):
            href = match[1]
            if href.startswith(("http://", "https://", "mailto:", "#")):
                continue
            target = href.split("#", 1)[0]
            if target and target not in pages:
                problems.append(f"{name}: links to {target}, which is not in the help folder")
    return problems


def check_anchors(pages: dict[str, str]) -> list[str]:
    """Every ``#name`` has to be an ``id`` on the page that receives it.

    ``check_links`` resolves the file half of a link and stops there, so a page can point at
    ``privacy.html#attached`` while nothing in ``privacy.html`` is called ``attached``: the reader
    lands on the right page one screen above the answer, and from where they were sitting the manual
    looked fine. Anchors are the half of this site that grows by hand — a new section is an ``<h2>``
    plus a link written in the same sitting, and the link is the part that gets the name wrong.
    """
    problems: list[str] = []
    for name, text in pages.items():
        for match in re.finditer(r'<a\b[^>]*\bhref="([^"]*)"', text):
            href = match[1]
            if href.startswith(("http://", "https://", "mailto:")):
                continue
            target, _, anchor = href.partition("#")
            if not anchor or (target and target not in pages):
                continue  # no anchor to check; `check_links` already reports a missing page
            if f'id="{anchor}"' not in (pages[target] if target else text):
                problems.append(
                    f"{name}: links {href}, and {target or name} has no id {anchor!r} to land on"
                )
    return problems


#: A setting path as it appears in prose: two or three lowercase segments, dotted.
PATH_IN_PROSE = re.compile(r"<code>\s*([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){1,2})\s*</code>")

#: A `<code>` in these pages means a setting path, a file name or a literal value. The dotted ones
#: would otherwise be read as settings — `start.ps1` looks exactly like a path — so a known file
#: ending is excluded by name rather than by hoping the prose never mentions a file.
FILE_ENDINGS = re.compile(
    r"\.(ps1|py|md|txt|json|toml|html|css|js|mjs|exe|log|db|csv|ya?ml|ini|cfg|bat|cmd|dll|gguf)$"
)


def check_paths(pages: dict[str, str], known: set[str]) -> list[str]:
    """Every dotted path named in the hand-written pages has to be a setting this build has."""
    problems: list[str] = []
    for name, text in pages.items():
        if name == GENERATED_PAGE:
            continue
        for match in PATH_IN_PROSE.finditer(text):
            path = match[1]
            if FILE_ENDINGS.search(path):
                continue
            if path not in known:
                problems.append(f"{name}: names {path}, which is not a setting this build has")
    return problems


def check_nav(pages: dict[str, str]) -> list[str]:
    """Every page carries the whole bar.

    The hand-written pages spell the nav out by hand, so a page can be linked from the generated one
    and still be a dead end from every other page in the site. That is not hypothetical: adding
    ``about.html`` on 2026-10-21 meant editing ten navs, and nothing here would have noticed if nine
    of them had been missed — the new page would have been reachable from the overview and from
    nothing else, which is the same failure as a broken link with a working target.
    """
    problems: list[str] = []
    for name, text in pages.items():
        nav = re.search(r'<nav class="sitenav">.*?</nav>', text, re.S)
        if nav is None:
            problems.append(f"{name} carries no sitenav at all")
            continue
        for href, _ in NAV:
            if f'href="{href}"' not in nav.group(0):
                problems.append(f"{name}'s nav does not link {href}")
    return problems


def check_assets(pages: dict[str, str]) -> list[str]:
    """Every page carries the stylesheet and the script.

    This is the check that the hand-written pages are still the same site as the generated one. It
    caught a real one: ten pages written by hand, and not one of them loading `help.js`, which the
    page still survives — the filter and the nav marking simply do nothing, and nothing says so.
    """
    problems: list[str] = []
    for name, text in pages.items():
        if 'href="help.css"' not in text:
            problems.append(f"{name} does not load help.css")
        if 'src="help.js"' not in text:
            problems.append(f"{name} does not load help.js")
    return problems


def check_covered(rows: list[dict[str, Any]], page: str) -> list[str]:
    """Every setting has to appear in the reference. This is the 'don't forget any' of this page.

    Matched against the markup the renderer emits for a row rather than against the prose pattern:
    a setting path can be a single word (`system_prompt`), and a prose pattern that allowed a single
    word would read every `<code>maximus</code>` on the site as a setting name.
    """
    missing = [
        str(row["path"])
        for row in rows
        if f"<dt><code>{html.escape(str(row['path']))}</code>" not in page
    ]
    return [f"{GENERATED_PAGE} does not describe {path}" for path in missing]


def main() -> int:
    rows = describe_rows()
    root_schema = AppConfig.model_json_schema()
    page = render_page(rows, root_schema)
    generated = HELP_DIR / GENERATED_PAGE
    generated.write_text(page, encoding="utf-8")

    pages = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(HELP_DIR.glob("*.html"))
    }
    problems = check_links(pages)
    problems += check_anchors(pages)
    problems += check_nav(pages)
    problems += check_assets(pages)
    problems += check_paths(pages, {str(row["path"]) for row in rows})
    problems += check_covered(rows, page)

    print(f"{GENERATED_PAGE}: {len(rows)} settings, {len(pages)} pages in help/")
    for name in sorted(pages):
        print(f"  {name}  {len(pages[name]):,} bytes")
    without_help = [str(row["path"]) for row in rows if not row.get("help")]
    if without_help:
        problems.append("settings_help.HELP has no sentence for: " + ", ".join(without_help))
    if problems:
        print("\n  FAIL")
        for problem in problems:
            print(f"    {problem}")
        return 1
    print("\n  ok  every link resolves to a page and to a place on it, every page carries the "
          "whole bar, every named path exists, every setting is described")
    return 0


if __name__ == "__main__":
    sys.exit(main())
