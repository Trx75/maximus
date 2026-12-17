"""Advertised tools, named and *classified*, before any of them can be called.

ADR-022's second decision is the one this file enforces: **25 tools are not 25
permissions**. A server advertises a list of names; a permission system needs to know what
each name *does*. So every tool here carries an effect, and a tool with no effect is not
offered at all — unavailable, not allowed.

The table below is not invented. It was written against the 25 names this machine's
Playwright server advertised on 2026-10-14 (``Playwright 1.64.0-alpha-1790635538000``,
protocol ``2025-11-25``, capabilities: tools only — see ``docs/DECISIONS.md`` ADR-022) and that
server is now captured too: ``fixtures/mcp-captures/playwright-0.0.83.json``, tracked, written by
``scripts/mcp-capture.py``, its 25 names re-measured unchanged on 2026-10-31 and compared against
the browser keys below by ``tests/test_mcp.py``. Until then the only record was an ad-hoc audit
file under the gitignored ``data/``. The desktop tier rests on
``fixtures/mcp-captures/windows-mcp-0.8.8.json``, same writer, same kind of check.
A server
that advertises a name this table does not know produces a problem line naming it, and a user
who wants it can classify it in ``[mcp].classify`` — which is the point: the classification is a
decision someone made, in a file they can read, not a default that quietly widened.

The classification is keyed on the tool's own name, so a second server advertising a name the
first one used inherits the first one's verdict. That is a real limit of a name-based table and
it is why the override may key on ``<server>:<name>``: when two servers use one name for
different things, the more specific key is the one that decides.

Two names are held apart from the rest on purpose: ``browser_evaluate`` and
``browser_run_code_unsafe`` execute arbitrary JavaScript in a logged-in browser. They are
classified as ``code-execution``, which means **not registered** unless the user lists them
in ``[mcp].register_tools`` — and even then the policy denies them unless ``[permissions].allow``
names them. A model that can run code in the user's session does not need a tool call to
take the machine; it needs one prompt.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import chain
from typing import Any

from jsonschema import Draft202012Validator

from ..diagnostics.logging_setup import SECRET_PATTERNS
from ..permissions.policy import EFFECTS, Effect
from .validation import InvalidSchema, argument_errors, compile_schema, unknown_arguments

log = logging.getLogger("maximus.mcp")

#: How much of a call's arguments the UI and the log may show. Enough to decide "yes, open
#: that page", short enough that a long form payload cannot fill an approval card.
MAX_ARGS_SUMMARY = 240

#: Argument names whose values never travel to the UI, whatever the schema says.
_SECRET_HINTS = ("password", "token", "secret", "api_key", "apikey", "authorization", "cookie")

#: The pseudo-server that owns the tools this build implements itself (``memory_remember``).
#: It is a server name like any other in the gate: the model is offered ``maximus_…``, the
#: policy table can name it, and an approval card can say who will act. A built-in tool gets
#: the same five checks as a subprocess's, because "the code is ours" is not an effect.
LOCAL_SERVER = "maximus"

#: The tool a desktop server keeps registered whatever else is turned off, and the only way to ask
#: who owns the mouse. Its presence in an advertised list is how this build says "that server acts
#: on the screen the person is looking at" — which is why ``mcp/desktop.py`` identifies a desktop
#: server by it rather than by a name a user could rename away from, and why the head gate
#: (ADR-092) treats such a server as already visible. Defined here because both layers need it and
#: this is the lower one: ``desktop.py`` imports it from here.
STATUS_TOOL = "ControlStatus"

#: name → effect, measured rather than guessed. See the module docstring.
_CLASSIFICATION: dict[str, Effect] = {
    # Reading. None of these change a page; a screenshot writes a local file, which is
    # reversible and is what the user asked for when they asked for a screenshot.
    "browser_snapshot": "read-only",
    "browser_find": "read-only",
    "browser_console_messages": "read-only",
    "browser_network_requests": "read-only",
    "browser_network_request": "read-only",
    "browser_wait_for": "read-only",
    "browser_take_screenshot": "reversible-write",
    # Writing to the page. Undoable by navigating, and every one is announced on the wire
    # as it happens.
    "browser_navigate": "reversible-write",
    "browser_navigate_back": "reversible-write",
    "browser_click": "reversible-write",
    "browser_type": "reversible-write",
    "browser_fill_form": "reversible-write",
    "browser_press_key": "reversible-write",
    "browser_select_option": "reversible-write",
    "browser_hover": "reversible-write",
    "browser_drag": "reversible-write",
    "browser_tabs": "reversible-write",
    "browser_resize": "reversible-write",
    "browser_emulate_media": "reversible-write",
    "browser_close": "reversible-write",
    # Reversible in the sense that the page can be reloaded, and neither is in
    # ``_LEAVES_THE_MACHINE`` by accident: both send a local file to a page, which is why
    # they carry ``confirm_first`` rather than a different effect.
    "browser_file_upload": "reversible-write",
    "browser_drop": "reversible-write",
    # Answering a dialog can commit an action on a live page — a purchase, a deletion, a
    # download. Nothing about it is undoable by pressing back.
    "browser_handle_dialog": "destructive",
    # Code, in whatever identity the browser is already logged in as.
    "browser_evaluate": "code-execution",
    "browser_run_code_unsafe": "code-execution",
    # ------------------------------------------------------------------ the desktop server
    #
    # The 21 names below are not a guess about what a project called Windows-MCP might do. They
    # are the names ``uvx windows-mcp==0.8.8 serve`` advertised to this build, with the arguments
    # each one takes, captured through the product's own ``child_environment()`` in
    # ``fixtures/mcp-captures/windows-mcp-0.8.8.json`` (first captured 2026-10-20, regenerated
    # 2026-10-31; the two agree on all 21 names, all 21 descriptions and all 21 schemas). The
    # server reports itself as a fastmcp version —
    # 4.1.1 in the first capture, 4.1.4 in the second — while the package is 0.8.8, which is one
    # reason the package is what gets pinned.
    #
    # The tier is chosen by what the measured description says the tool does, not by the word
    # "desktop". Reading the screen changes nothing on it, so it is read-only. Pressing things
    # changes whatever window happens to have focus, which is not undoable by navigating back —
    # those are reversible-write carrying their own reason, so the card says what the call does
    # instead of borrowing the browser's sentence for it. Launching a program, killing a process,
    # writing the registry and deleting a path are destructive by name. And ``PowerShell`` is a
    # shell: see the note on it below, and the reason it is not registered.
    "ControlStatus": "read-only",
    "DisplayInventory": "read-only",
    "Screenshot": "read-only",
    "Snapshot": "read-only",
    "Wait": "read-only",
    "WaitFor": "read-only",
    # A fetch of a URL, answered by an HTTP request rather than by a browser session. Nothing on
    # this machine changes; what leaves it is the address asked for, which is true of any read.
    "Scrape": "read-only",
    "Click": "reversible-write",
    "Move": "reversible-write",
    "Scroll": "reversible-write",
    "Type": "reversible-write",
    "MultiEdit": "reversible-write",
    "MultiSelect": "reversible-write",
    "Shortcut": "reversible-write",
    "Clipboard": "reversible-write",
    "Notification": "reversible-write",
    # Each of these can end something or rewrite something outside the desktop's own state, and
    # none of them is undone by doing the reverse action — a killed process does not come back
    # with its window, and a deleted path has no undo.
    "App": "destructive",
    "Process": "destructive",
    "Registry": "destructive",
    "FileSystem": "destructive",
    # ``PowerShell`` is the reason this server needed reading rather than trusting. Its own
    # description says it is "a comprehensive system tool for executing any PowerShell commands",
    # and it is a second shell next to the one this build already bounds: ``[shell].enabled`` does
    # not gate it, ``[shell].timeout_s`` does not bound it (the timeout is an argument the model
    # chooses), ``[shell].cwd`` does not place it, ``[shell].max_output_chars`` does not cap it,
    # and the head/headless chip does not decide whether a window appears. Naming it in
    # ``[permissions].confirm`` would ask a person before a command this build has no bounds on.
    "PowerShell": "code-execution",
    # (The 38 ``google-search:*`` rows that stood here left with the server itself on 2026-11-14,
    # ADR-183. They had been read, never run: every name came out of the 0.3.2 wheel's own
    # ``server.py`` on 2026-10-21 after checking its sha256 against PyPI's digest, and the tiers
    # carried the person's policy for that server — reads free, every action asked, and asked in a
    # sentence that named the credentials some of those calls carried as arguments. The scoping
    # rule those rows introduced stands with the block below, and the test that pins a scoped
    # verdict not travelling to a stranger was retargeted onto it.)
    # ------------------------------------------------------------------ the mail server
    #
    # The 91 names below are the tools ``corresync@0.9.4`` advertised to this build — the server
    # ran on this machine (installed from the MCP registry's own ``io.github.nkiyohara/corresync``
    # entry, connected, 91 tools listed) — and this is the first shipped block whose tiers are
    # **not this build's reading**. They are the person at this machine's per-tool verdicts,
    # typed tool by tool through the panel's tier picker (ADR-157) on 2026-11-08 and read back
    # out of that machine's settings file on 2026-11-08: **34 read-only, 40 reversible-write,
    # 17 destructive**. They ship because the bundle now ships with the build (ADR-159), and a
    # bundle that arrives unclassified would have 91 refused tools on a person who has already
    # judged each one; every line here stays overridable through ``[mcp].classify``, and the
    # picker's *unset* falls back to these verdicts rather than to nothing.
    #
    # Scoped keys — the rule the shipped search server introduced (its own block left with it,
    # ADR-183) and with more force still here: ``task_list``, ``settings_show``, ``monitor_status``
    # are ordinary words, and a bare verdict here would
    # classify the next server that uses one by what Corresync does with it.
    #
    # Read the tiers before calling them mechanical. Most writes come in a preview / ``*_commit``
    # pair — the server's own guarded flow — and the verdicts do not treat the halves alike:
    # ``mail_send`` is reversible-write and ``mail_send_commit`` is destructive, because the
    # commit is the mail leaving; ``calendar_create_commit`` stays reversible-write, because an
    # event a later cancel can take back is a different act from mailing a stranger; and
    # ``saved_queries_list`` is a listing they marked by hand. Those differences are judgements,
    # not derivations, which is exactly why they are recorded as a person's and not smoothed into
    # a rule this build invents.
    "corresync:account_discover": "read-only",
    "corresync:account_list": "read-only",
    "corresync:account_show": "read-only",
    "corresync:account_status": "read-only",
    "corresync:agenda_list": "read-only",
    "corresync:calendar_list": "read-only",
    "corresync:calendar_list_folders": "read-only",
    "corresync:conversation_membership": "read-only",
    "corresync:events_list": "read-only",
    "corresync:mail_get_attachment": "read-only",
    "corresync:mail_get_attachment_commit": "read-only",
    "corresync:mail_get_body": "read-only",
    "corresync:mail_get_body_commit": "read-only",
    "corresync:mail_list": "read-only",
    "corresync:mail_list_folders": "read-only",
    "corresync:mail_search": "read-only",
    "corresync:mail_search_all": "read-only",
    "corresync:mail_set_read_state": "read-only",
    "corresync:message_conversations": "read-only",
    "corresync:message_get": "read-only",
    "corresync:message_get_attachment": "read-only",
    "corresync:message_get_attachment_commit": "read-only",
    "corresync:message_get_commit": "read-only",
    "corresync:message_list": "read-only",
    "corresync:message_search": "read-only",
    "corresync:message_sync": "read-only",
    "corresync:monitor_status": "read-only",
    "corresync:saved_query_run": "read-only",
    "corresync:saved_query_show": "read-only",
    "corresync:settings_show": "read-only",
    "corresync:task_get": "read-only",
    "corresync:task_list": "read-only",
    "corresync:task_list_all": "read-only",
    "corresync:task_lists": "read-only",
    "corresync:account_add": "reversible-write",
    "corresync:account_remove": "reversible-write",
    "corresync:account_rename": "reversible-write",
    "corresync:account_rename_commit": "reversible-write",
    "corresync:calendar_cancel": "reversible-write",
    "corresync:calendar_create": "reversible-write",
    "corresync:calendar_create_commit": "reversible-write",
    "corresync:calendar_update": "reversible-write",
    "corresync:conversation_create": "reversible-write",
    "corresync:conversation_create_commit": "reversible-write",
    "corresync:conversation_membership_commit": "reversible-write",
    "corresync:event_acknowledge": "reversible-write",
    "corresync:mail_create_draft": "reversible-write",
    "corresync:mail_create_draft_commit": "reversible-write",
    "corresync:mail_delete": "reversible-write",
    "corresync:mail_move": "reversible-write",
    "corresync:mail_move_commit": "reversible-write",
    "corresync:mail_send": "reversible-write",
    "corresync:mail_send_draft": "reversible-write",
    "corresync:mail_send_draft_commit": "reversible-write",
    "corresync:mail_set_read_state_commit": "reversible-write",
    "corresync:message_delete": "reversible-write",
    "corresync:message_edit": "reversible-write",
    "corresync:message_react": "reversible-write",
    "corresync:message_send": "reversible-write",
    "corresync:saved_queries_list": "reversible-write",
    "corresync:saved_queries_purge": "reversible-write",
    "corresync:saved_query_delete": "reversible-write",
    "corresync:saved_query_save_calendar": "reversible-write",
    "corresync:saved_query_save_mail": "reversible-write",
    "corresync:settings_update": "reversible-write",
    "corresync:task_complete": "reversible-write",
    "corresync:task_create": "reversible-write",
    "corresync:task_create_commit": "reversible-write",
    "corresync:task_delete": "reversible-write",
    "corresync:task_reopen": "reversible-write",
    "corresync:task_reopen_commit": "reversible-write",
    "corresync:task_search": "reversible-write",
    "corresync:task_sync": "reversible-write",
    "corresync:task_update": "reversible-write",
    "corresync:account_add_commit": "destructive",
    "corresync:account_remove_commit": "destructive",
    "corresync:calendar_cancel_commit": "destructive",
    "corresync:calendar_update_commit": "destructive",
    "corresync:mail_delete_commit": "destructive",
    "corresync:mail_send_commit": "destructive",
    "corresync:message_delete_commit": "destructive",
    "corresync:message_edit_commit": "destructive",
    "corresync:message_react_commit": "destructive",
    "corresync:message_send_commit": "destructive",
    "corresync:saved_queries_purge_commit": "destructive",
    "corresync:saved_query_delete_commit": "destructive",
    "corresync:saved_query_save_commit": "destructive",
    "corresync:settings_update_commit": "destructive",
    "corresync:task_complete_commit": "destructive",
    "corresync:task_delete_commit": "destructive",
    "corresync:task_update_commit": "destructive",
}

#: Tools that ask even when their tier would let them run, each with the sentence the approval
#: card shows. A map rather than a set because the sentence has to be about *this* tool: the two
#: browser entries used to be the whole list, and a desktop tool inheriting "the payload leaves
#: this machine" would be a card describing an action it is not doing.
_CONFIRM_FIRST: dict[str, str] = {
    # Reversible, but the payload leaves this machine. Un-clicking a button is free; taking
    # back a file that is now on someone else's server is not.
    "browser_file_upload": (
        "this call sends the contents of a local file to a page outside this machine"
    ),
    "browser_drop": "this call sends the contents of a local file to a page outside this machine",
    # Reversible in the sense that the desktop can be put back by hand, and asked anyway because
    # the thing being changed is a real window rather than a page this build is driving.
    "Click": "this presses a mouse button in whatever window is at that point on this desktop",
    "Move": "this moves the real cursor, and with drag=True it drops what is held where it lands",
    "Scroll": "this turns the wheel in a real window, which can move a control in or out of reach",
    "Type": "this types into whatever field has focus, and press_enter=True submits what it typed",
    "MultiEdit": "this writes text into several fields of a real window in one call",
    "MultiSelect": "this selects several items in a real window, arming them for the next action",
    "Shortcut": (
        "this presses a key combination on the real desktop, and which application receives it is "
        "decided by whatever has focus at that moment"
    ),
    "Clipboard": (
        "this reads or replaces the clipboard, which on this machine holds whatever was copied "
        "last — passwords included"
    ),
    "Notification": "this shows a Windows toast on this screen, under an app id the call chooses",
    # (The fifteen scoped ``google-search:*`` sentences that stood here — cards naming where an
    # image goes, whose mailbox the arguments carry, whose archive cannot be taken back — left
    # with the server on 2026-11-14, ADR-183. The scoping law they obeyed is the one the
    # ``confirm_reason`` below reads scoped-first for, and it stands untouched.)
}


def confirm_reason(server: str, remote: str) -> str:
    """The card sentence for a tool that asks whatever its tier says, or ``""``.

    Scoped first, then bare — the same order :func:`classify` reads its tables in, so a sentence
    written about one server's tool cannot be inherited by another server's same-named one.
    """
    return _CONFIRM_FIRST.get(f"{server}:{remote}", "") or _CONFIRM_FIRST.get(remote, "")


@dataclass(frozen=True)
class ToolSpec:
    """One advertised tool, as this build understands it."""

    name: str  # the name the model is offered: ``<server>_<remote>``
    server: str
    remote_name: str
    description: str
    effect: Effect
    input_schema: Mapping[str, Any] = field(default_factory=dict)
    confirm_first: bool = False
    confirm_reason: str = ""

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "server": self.server,
            "tool": self.remote_name,
            "effect": self.effect,
            "confirm_first": self.confirm_first,
        }


@dataclass
class ToolRow:
    """One tool a server advertised, and why this build does or does not offer it.

    The registry's refusals used to exist only as problem *lines* — sentences for the log and for
    ``ToolSurface.problems``. A panel that puts a switch beside every advertised tool needs the
    same facts in fields, because a switch drawn next to a tool that was refused for some other
    reason is a control that does nothing when it is clicked, and the person has no way to find
    out why. So ``reason`` says which gate stopped it, and ``enabled`` says what the person asked
    for — two different things, and a row can be one without the other.
    """

    server: str
    remote_name: str
    effect: Effect
    #: The person's own switch. False only because they turned this tool off (ADR-068).
    enabled: bool
    #: Whether the model is offered it right now.
    offered: bool
    #: What blocks it: ``off``, ``unclassified``, ``code-execution``, ``invalid schema``,
    #: ``name collision``, ``head mode`` (ADR-092), or empty when nothing does.
    reason: str = ""


def _row(
    server: str,
    remote: str,
    effect: Effect,
    *,
    wanted: bool,
    offered: bool = False,
    reason: str = "",
) -> ToolRow:
    """One advertised tool's row, so the places that build one cannot disagree."""
    return ToolRow(
        server=server,
        remote_name=remote,
        effect=effect,
        enabled=wanted,
        offered=offered,
        reason=reason,
    )


def _collision_problem(server: str, remote: str, owner: str) -> str:
    """The sentence for a qualified name somebody else already holds.

    Written once because three paths can meet a collision — an advertisement, a switch put back by
    hand, and a switch put back by the head gate — and a person comparing the panel with the log
    should be reading one sentence rather than three near-copies of it.
    """
    name = f"{server}_{remote}"
    return (
        f"{server}: {remote} would be offered as {name!r}, which {owner} already holds — "
        "rename one of them, or this tool stays unoffered"
    )


def summarise_arguments(arguments: Mapping[str, Any]) -> str:
    """A short, safe rendering of a call's arguments, for the UI and the log.

    Values are truncated and anything that looks like a credential is replaced by its
    length. A tool call's arguments are data the model chose, and an approval card that
    prints them in full can print a password the user pasted into a form.

    **Two guards, and the second one is the correction.** ``_SECRET_HINTS`` looks at the argument
    *name* — ``password=…`` is hidden whatever its value. It cannot see a credential sitting in a
    value under a neutral name, which is the common case: ``browser_type`` sends the text under
    ``text``, ``browser_navigate`` under ``url``, and a card that shows "the page can be undone by
    navigating back" while printing the password verbatim has described the action and leaked the
    secret in one sentence. So the rendered value also goes through the log's own
    ``SECRET_PATTERNS`` — the same set, because "safe to write to disk" and "safe to put on an
    approval card in every open window" are the same rule, and two lists drift.

    What neither guard can do is recognise a credential that has no shape at all: a password typed
    into a form is just text. That is why the card shows the *action* and the person decides.
    """
    parts: list[str] = []
    for key, value in arguments.items():
        if any(hint in key.lower() for hint in _SECRET_HINTS):
            rendered = f"<{len(str(value))} chars, not shown>"
        elif isinstance(value, str):
            rendered = value
        elif isinstance(value, (int, float, bool)) or value is None:
            rendered = json.dumps(value)
        else:
            rendered = json.dumps(value, ensure_ascii=False, default=str)
        # Scrubbed before anything is cut, and the order is the fix. Truncating first can leave a
        # credential shorter than the pattern that recognises it — the vendor pattern asks for
        # twelve characters after ``sk-``, and a value cut at eighty leaves whatever fell inside
        # that window on the card in the clear. Cutting after the scrub can only shorten text that
        # is already safe to show.
        for pattern in SECRET_PATTERNS:
            rendered = pattern.sub("[redacted]", rendered)
        if len(rendered) > 80:
            rendered = f"{rendered[:77]}…"
        parts.append(f"{key}={rendered}")
    joined = ", ".join(parts)
    return joined if len(joined) <= MAX_ARGS_SUMMARY else f"{joined[: MAX_ARGS_SUMMARY - 1]}…"


def classify(
    remote_name: str, overrides: Mapping[str, str] = {}, server: str = ""
) -> tuple[Effect, str | None]:
    """The effect of a tool, and the problem if it has none.

    ``overrides`` may key on the bare name or on ``<server>:<name>``, so a user can classify
    one server's tool without also classifying another server's identically named one. The
    built-in table accepts the same two shapes (ADR-069): a shipped server whose tool names are
    ordinary words — ``subscribe``, ``read_document`` — is classified under its own server, so
    the verdict cannot travel to a server nobody has read yet.
    """
    keys = [remote_name] if not server else [f"{server}:{remote_name}", remote_name]
    for key in keys:
        if key in overrides:
            candidate = overrides[key]
            if candidate not in EFFECTS:
                return "unclassified", (
                    f"[mcp].classify maps {key!r} to {candidate!r}, which is not one of "
                    f"{', '.join(EFFECTS)}"
                )
            return candidate, None
    effect: Effect | None = next(
        (_CLASSIFICATION[key] for key in keys if key in _CLASSIFICATION), None
    )
    if effect is None:
        return "unclassified", (
            f"{remote_name} is not classified, so it is not offered to the model — add "
            f"it to [mcp].classify as one of {', '.join(EFFECTS)} if you know what it does"
        )
    return effect, None


def tool_fields(tool: Any) -> tuple[str, str, Mapping[str, Any]]:
    """``(name, description, inputSchema)`` from an SDK Tool or from a plain mapping.

    Written against the measured shape — ``Tool(name, description, inputSchema, ...)`` —
    and tolerant of a dict so the registry is testable without a subprocess. Public
    because ``maximus mcp --schemas`` reads the same two shapes to write the audit file.
    """
    if isinstance(tool, Mapping):
        return (
            str(tool.get("name") or ""),
            str(tool.get("description") or ""),
            tool.get("inputSchema") or {},
        )
    return (
        str(getattr(tool, "name", "") or ""),
        str(getattr(tool, "description", "") or ""),
        getattr(tool, "inputSchema", None) or {},
    )


class ToolRegistry:
    """The tools currently offered, per server, with their schemas compiled.

    A server's list is replaced wholesale when it re-advertises, so a tool that disappears
    cannot be called a turn later because a stale entry survived.

    ``disabled_tools`` is the person's veto, per server, read from
    ``<data dir>/mcp_servers.json`` by ``mcp/own.py``. It is a set of *exceptions*: a tool that is
    not named there is offered if it clears the gates below, which is what makes a tool a server
    starts advertising next week need nothing written for it (ADR-068).

    ``headed`` and ``head_allowed`` are the same file's other decision about the offer, one level
    up (ADR-092): whether the person is watching right now, and which servers they have allowed to
    act while they are. ``head_exempt`` names the rows that question does not apply to — the
    browser row this build assembled itself — and is passed in rather than inferred here, because
    this file has no idea which server the browser layer put together. The desktop half of the
    exemption is inferred, from the ``ControlStatus`` row in the advertisement, and needs nothing
    passed.
    """

    def __init__(
        self,
        *,
        classify_overrides: Mapping[str, str] | None = None,
        register: Sequence[str] = (),
        disabled_tools: Mapping[str, Sequence[str]] | None = None,
        headed: bool = False,
        head_allowed: Iterable[str] = (),
        head_exempt: Iterable[str] = (),
        head_refused: Iterable[str] = (),
        worker_servers: Iterable[str] = (),
    ) -> None:
        self._classify = dict(classify_overrides or {})
        self._register = set(register)
        #: Servers whose every tool is code execution until a person says otherwise (ADR-028).
        #:
        #: A delegated worker is a program with a shell inside it, and its tool names are its
        #: own — ``run_task``, ``apply_patch``, whatever it invents — so the built-in table has
        #: nothing to read them up in, and "unclassified" would be the answer for every one of
        #: them. Unclassified and code-execution reach the same place today (neither is offered),
        #: but they are not the same sentence tomorrow: an unclassified tool invites a person to
        #: add it to ``[mcp].classify`` as if the missing verdict were a formality, while a
        #: worker's tool is code execution *by what the worker is*. The default is the honest
        #: label, and it is a floor, not a ceiling: an explicit ``[mcp].classify`` row still
        #: wins, because that is a person's verdict and this table is a guess about a program
        #: this repository has never run.
        self._worker_servers = {name for name in worker_servers if name}
        self._disabled: dict[str, set[str]] = {
            server: set(names) for server, names in (disabled_tools or {}).items() if names
        }
        #: The state of the head/headless chip, as this process understands it (ADR-092).
        self._headed = headed
        #: Servers allowed to act while the person watches. Absent means refused — the polarity the
        #: other lists do not use, argued in ``mcp/own.py::McpServerStore.set_head_allowed``.
        self._head_allowed = {name for name in head_allowed if name}
        #: Rows the chip's *default* answers for, by name: the browser window is the thing being
        #: watched, so it starts allowed and a person names it in ``head_refused`` to take that back
        #: (ADR-110, narrowing ADR-092's exemption from "the question does not apply" to "the answer
        #: starts yes").
        self._head_exempt = {name for name in head_exempt if name}
        #: The watched surfaces a person has refused. Absence is permission here, the mirror of
        #: ``head_allowed`` above, and the two lists are separate because their absences mean
        #: opposite things.
        self._head_refused = {name for name in head_refused if name}
        self._by_server: dict[str, dict[str, ToolSpec]] = {}
        # Built-in tools are held apart from the per-server lists rather than filed under a
        # fake server: ``replace_server`` and ``remove_server`` rewrite a server's whole
        # advertisement, and a tool this build implements must not be collateral damage when
        # a browser restarts.
        self._local: dict[str, ToolSpec] = {}
        #: Per server, every tool this build *built* from the advertisement, offered or not, with
        #: its validator: the pool a switch re-offers from. Holding the validator avoids
        #: recompiling a schema the server sent, and holding the spec avoids asking a server for
        #: its whole list again just to put one tool back.
        self._held: dict[str, dict[str, tuple[ToolSpec, Draft202012Validator]]] = {}
        #: Per server, one row per advertised tool — including the ones a gate refused — so the
        #: panel can show a switch and the reason beside it.
        self._rows: dict[str, dict[str, ToolRow]] = {}
        self._validators: dict[str, Draft202012Validator] = {}
        self._schemas: dict[str, Mapping[str, Any]] = {}
        self._problems: list[str] = []

    # ------------------------------------------------------------------- population

    def replace_server(self, server: str, tools: Iterable[Any]) -> tuple[str, ...]:
        """Adopt one server's advertised list. Returns the problems found in it.

        Every named tool produces a :class:`ToolRow`, whether it was offered, refused by a gate or
        switched off by hand — that is what lets the panel show one switch per advertised tool
        instead of one per tool that happened to survive. The gates run in their existing order and
        the person's veto is applied last, so a tool that classification refused still says
        ``unclassified`` rather than ``off``: switching it back on would not offer it, and a row
        that implied otherwise would be a control that does nothing.
        """
        specs: dict[str, ToolSpec] = {}
        held: dict[str, tuple[ToolSpec, Draft202012Validator]] = {}
        rows: dict[str, ToolRow] = {}
        validators: dict[str, Draft202012Validator] = {}
        problems: list[str] = []
        off = self._disabled.get(server, set())
        for tool in tools:
            remote, description, schema = tool_fields(tool)
            if not remote:
                problems.append(f"{server}: advertised a tool with no name")
                continue
            # The person's switch, recorded whatever the gates decide.
            wanted = remote not in off
            effect, problem = classify(remote, self._classify, server)
            # (ADR-179 audit, A1) The worker floor used to fire only when classification FAILED,
            # so a worker tool whose bare name happened to sit in the built-in ``_CLASSIFICATION``
            # table borrowed that verdict: a worker inventing a ``browser_click`` read as
            # reversible-write, exactly the bypass ADR-028's floor exists to prevent. The floor
            # now covers every built-in-table verdict; one thing still beats it — a person's own
            # ``[mcp].classify`` row (qualified or bare), because that row is a verdict and the
            # table is a guess about a program this repository has never run. A present-but-bogus
            # row keeps its "not one of the EFFECTS" problem instead of being silently rewritten.
            if (
                server in self._worker_servers
                and not {remote, f"{server}:{remote}"} & self._classify.keys()
            ):
                effect, problem = "code-execution", None
            if problem is not None:
                problems.append(f"{server}: {problem}")
                rows[remote] = _row(server, remote, effect, wanted=wanted, reason="unclassified")
                continue
            # Both spellings, the same two :meth:`classify` accepts. A person who writes the
            # qualified form here — which is the form the neighbouring hatch documents, and the
            # only form that says *which* server's ``run_command`` they mean — would otherwise be
            # told to add it to the very list they just added it to.
            if effect == "code-execution" and not {remote, f"{server}:{remote}"} & self._register:
                problems.append(
                    f"{server}: {remote} executes arbitrary code and is not registered — "
                    f"add it to [mcp].register_tools if you mean to offer it, and it will "
                    "still need an explicit [permissions].allow entry"
                )
                rows[remote] = _row(server, remote, effect, wanted=wanted, reason="code-execution")
                continue
            try:
                validator = compile_schema(schema)
            except InvalidSchema as exc:
                problems.append(f"{server}: {remote} — {exc}")
                rows[remote] = _row(server, remote, effect, wanted=wanted, reason="invalid schema")
                continue
            name = f"{server}_{remote}"
            owner = self._name_owner(name, server)
            if owner is not None:
                # Refused by name rather than offered under a spelling that already means
                # something else — see :meth:`_name_owner`. The row is still written, with the
                # collision as its reason, so the panel shows the tool and says why it is not on
                # the offer instead of dropping a row the person can see the server advertising.
                problems.append(_collision_problem(server, remote, owner))
                rows[remote] = _row(
                    server, remote, effect, wanted=wanted, reason="name collision"
                )
                continue
            reason = confirm_reason(server, remote)
            spec = ToolSpec(
                name=name,
                server=server,
                remote_name=remote,
                description=description or f"{server}: {remote}",
                effect=effect,
                input_schema=schema,
                confirm_first=bool(reason),
                confirm_reason=reason,
            )
            held[remote] = (spec, validator)
            if not wanted:
                rows[remote] = _row(server, remote, effect, wanted=False, reason="off")
                log.info(
                    "mcp registry: %s: %s is switched off in the tool panel, so it is not offered",
                    server,
                    remote,
                )
                continue
            specs[name] = spec
            validators[name] = validator
            self._schemas[name] = schema
            rows[remote] = _row(server, remote, effect, wanted=True, offered=True)

        self._by_server[server] = specs
        self._held[server] = held
        self._rows[server] = rows
        self._validators.update(validators)
        # The head gate, read off the list that was just adopted rather than off the one before
        # it: a desktop server's first advertisement is the only evidence this process has that it
        # *is* a desktop server, and a gate computed from the previous list would have blocked its
        # tools before that evidence existed. A re-advertisement is idempotent either way, which
        # is what lets :meth:`set_head_mode` stay out of the owner task's queue.
        problems.extend(self._apply_head(server))
        self._problems = [p for p in self._problems if not p.startswith(f"{server}: ")]
        self._problems.extend(problems)
        for problem in problems:
            log.warning("mcp registry: %s", problem)
        switched = sum(1 for r in rows.values() if r.reason == "off")
        held_back = sum(1 for r in rows.values() if r.reason == "head mode")
        log.info(
            "mcp registry: %s offers %d tool(s)%s",
            server,
            len(self._by_server[server]),
            "".join(
                [
                    f" ({len(problems)} refused)" if problems else "",
                    f" ({switched} switched off by hand)" if switched else "",
                    f" ({held_back} held back while you watch)" if held_back else "",
                ]
            ),
        )
        return tuple(problems)

    def remove_server(self, server: str) -> None:
        specs = self._by_server.pop(server, {})
        for name in specs:
            self._validators.pop(name, None)
            self._schemas.pop(name, None)
        # The rows and the held specs go with the session — there is nothing to say about a tool
        # this process can no longer see. The *veto* stays: it is a decision the person made, and
        # it is what the next advertisement is filtered by.
        self._held.pop(server, None)
        self._rows.pop(server, None)
        self._problems = [p for p in self._problems if not p.startswith(f"{server}: ")]

    def _name_owner(self, qualified: str, except_server: str) -> str | None:
        """Which other holder already owns this qualified name, or ``None`` if nobody does.

        ``{server}_{remote}`` is not unique on its own. A server called ``a_b`` advertising ``c``
        and a server called ``a`` advertising ``b_c`` both produce ``a_b_c``, and the two maps
        keyed by that name — the offer, and the compiled validator the runner checks arguments
        against — would then disagree: the model could be offered one tool, have its arguments
        checked against the other one's schema, and be answered by whichever server happened to be
        registered first. Built-in tools are checked too, because :meth:`resolve` answers a
        built-in before an MCP tool and a collision there hides a tool the person just connected.
        """
        if qualified in self._local:
            return f"a built-in tool of this build ({LOCAL_SERVER})"
        for server, specs in self._by_server.items():
            if server != except_server and qualified in specs:
                return server
        return None

    def set_tool_enabled(self, server: str, remote: str, enabled: bool) -> str:
        """Move one advertised tool in or out of the offer, without touching its server.

        Returns "" or the reason it could not be done. The spec and its validator were kept when
        the server advertised them, so switching a tool back on neither re-asks the server for its
        list nor re-runs the gate on a list that has not changed — and a tool that *failed* the
        gate is not in the pool to be re-offered from, which is why ``enabled`` on a row and
        ``offered`` on it are different fields.

        This is the one tool-related change that is live rather than waiting for a restart, and it
        is live in the safe direction: switching off takes a tool away from the model now.
        Switching on puts back a tool from a server this build already connected to and already
        classified — it cannot introduce a server, a command line or a name nobody classified,
        which is what ADR-051 keeps fixed at startup.
        """
        rows = self._rows.get(server, {})
        found = rows.get(remote)
        if found is None:
            return (
                f"{server} has advertised no tool named {remote} to this process — a tool can be "
                "switched only while its server is connected and has answered"
            )
        if enabled:
            self._disabled.get(server, set()).discard(remote)
        else:
            self._disabled.setdefault(server, set()).add(remote)
        found.enabled = enabled

        name = f"{server}_{remote}"
        held = self._held.get(server, {}).get(remote)
        if held is None:
            # A gate this switch is not allowed to undo. The decision is still recorded, so the
            # row reads the way the person left it and the reason beside it says what really
            # blocks the tool.
            found.offered = False
            log.info(
                "mcp registry: %s: %s switched %s — it stays unoffered (%s)",
                server,
                remote,
                "on" if enabled else "off",
                found.reason,
            )
            return ""

        spec, validator = held
        specs = self._by_server.setdefault(server, {})
        if enabled:
            owner = self._name_owner(name, server)
            if owner is not None:
                # The same collision rule, on the one path that can put a name back after the
                # advertisement: a tool switched off at startup left its name unclaimed, and a
                # second server may have taken it in the meantime. Refusing the switch is the
                # honest answer — the row stays unoffered with this sentence beside it.
                found.offered = False
                found.reason = "name collision"
                return _collision_problem(server, remote, owner)
            if self._head_blocks(server):
                # The chip is a gate this switch cannot undo, and the same rule as a gate that
                # refused the tool at advertisement: the decision is recorded, the row reads the way
                # the person left it, and the reason beside the switch says what really keeps the
                # tool out of the offer. Moving the chip back offers it.
                found.offered = False
                found.reason = "head mode"
                log.info(
                    "mcp registry: %s: %s switched on — it stays unoffered, because you are "
                    "watching and this server is not allowed in head mode",
                    server,
                    remote,
                )
                return ""
            specs[name] = spec
            self._validators[name] = validator
            self._schemas[name] = spec.input_schema
            found.offered = True
            found.reason = ""
        else:
            specs.pop(name, None)
            self._validators.pop(name, None)
            self._schemas.pop(name, None)
            found.offered = False
            found.reason = "off"
        log.info(
            "mcp registry: %s: %s switched %s — %d tool(s) offered by this server",
            server,
            remote,
            "on" if enabled else "off",
            len(specs),
        )
        return ""

    # --------------------------------------------------------------------- head mode

    def is_head_exempt(self, server: str) -> bool:
        """Whether this row is one of the surfaces the chip is *about* (ADR-092, as ADR-110 re-read
        it).

        Since ADR-110 this answers which rows **start allowed** in head mode, not which rows the
        chip cannot speak for. The two readings were the same until someone asked for the switch on
        every row: refusing an exempt server is a decision a person can now take, and the exemption
        is what makes the un-decided state "allowed" for it rather than "refused". Which rows keep
        that default has not moved, and neither has why — see the two derivations below.

        Two kinds of row are exempt, and both are the surface the person is already looking at
        rather than a name on a list. The browser row this build assembled itself is passed in as
        ``head_exempt``, because this file cannot know which server the browser layer put
        together. The desktop half is read from the advertisement: a server offering
        ``ControlStatus`` acts on the screen you are watching, which is exactly how
        ``mcp/desktop.py`` recognises one. A person who renames their desktop entry is still
        exempt, and so is a second one — a name-based rule would be neither.
        """
        if server in self._head_exempt:
            return True
        return self.advertises(server, STATUS_TOOL)

    def advertises(self, server: str, remote_name: str) -> bool:
        """Whether this server advertises that tool at all — switched off included.

        Not the same question as :meth:`resolve`, which answers about the live offer. Several rules
        in this file are about *what the server is*, and a person's own switch does not change that:
        a desktop server is a desktop server whether or not its ``ControlStatus`` tool is currently
        clickable. Reading those rules off the live offer makes one switch undo another — turning
        off the status tool, a reasonable thing to want, used to switch off the desktop lease for
        every other tool that server offers, so the next click stopped waiting for quiet and landed
        on top of the person's own hand.

        Read off the rows rather than the specs: the rows are written for every tool the server
        advertised, including one this build refused for a name collision, so the answer does not
        depend on which of our own rules the tool happened to trip.
        """
        return any(
            row.remote_name == remote_name for row in self._rows.get(server, {}).values()
        )

    def _head_blocks(self, server: str) -> bool:
        """Whether head mode is refusing this server's tools at this moment.

        Two halves, one per kind of row (ADR-110). An ordinary row is refused unless the person
        named it in the allow-list — ADR-092's polarity, unchanged, and the one that makes a server
        added next week arrive blocked rather than arrive open. A watched surface is refused only
        when the person named it in the refusal list, because the chip is about *that* row and its
        un-decided state is allowed. Each half reads one list and never the other's, which is what
        stops an allow entry for an ordinary row and a refusal entry for a watched surface from
        both meaning nothing.
        """
        if self.is_head_exempt(server):
            return self._headed and server in self._head_refused
        return self._headed and server not in self._head_allowed

    def set_head_allowed(self, server: str, allowed: bool) -> None:
        """One row's "Head" switch: may this server act while the person watches (ADR-092, ADR-110)?

        The decision is written to disk by the caller before this runs, exactly as a tool switch's
        is, so a process with no tool servers still keeps it and the next advertisement filters by
        it. Only this server's rows move.

        Which of the two lists it lands in follows the row, not the caller: an exempt row moves in
        the refusal list (off means named, on means unnamed) and an ordinary row moves in the
        allow-list (on means named, off means unnamed). The registry is the only object here that
        has seen an advertisement, so it is the only one that can tell the two kinds apart — and
        the caller writes the matching file key off the row it is looking at, so the two cannot
        drift.
        """
        if self.is_head_exempt(server):
            if allowed:
                self._head_refused.discard(server)
            else:
                self._head_refused.add(server)
        elif allowed:
            self._head_allowed.add(server)
        else:
            self._head_allowed.discard(server)
        self._note(self._apply_head(server))

    def set_head_mode(
        self, *, headed: bool, allowed: Iterable[str], refused: Iterable[str]
    ) -> None:
        """The head/headless chip moved: re-gate every server the chip speaks for, in both of the
        gate's halves (ADR-092, ADR-110).

        ``allowed`` and ``refused`` replace the whole sets rather than one name, because the caller
        reads them from the definitions file and that file is the authority. A set handed over is
        the same answer the next start will get, and two places deciding which names belong in it
        is how a panel and a restart end up disagreeing about what the model can reach. Both are
        required rather than defaulted: the chip moves one gate that now has two halves, and a
        caller that passes only one would be re-gating half the rows on screen.

        Not queued to the owner task, and that is a decision rather than an oversight. It awaits
        nothing, so it cannot land in the middle of another task's rewrite of the registry — the
        hazard that puts :meth:`set_tool_enabled` in the queue — and it changes no connection:
        every server stays open and keeps advertising, and :meth:`replace_server` re-derives the
        same gate from the same state on the next advertisement. An ordering against a restart is
        uninteresting when both ends compute the answer from one state.
        """
        self._headed = headed
        self._head_allowed = {name for name in allowed if name}
        self._head_refused = {name for name in refused if name}
        for server in sorted(self._rows):
            self._note(self._apply_head(server))
        log.info(
            "mcp registry: %d tool(s) offered with the machine in %s mode",
            len(self.tools()),
            "head" if headed else "headless",
        )

    def _apply_head(self, server: str) -> tuple[str, ...]:
        """Bring one server's advertised tools in or out of the offer for the current head state.

        Returns the sentences for a name that could not be put back — the same collision the
        advertisement refuses, met on the one path that can claim a name after it was let go: a
        server hidden while you watch leaves its qualified names unclaimed, and another server may
        have taken one in the meantime.

        A row unoffered for a different reason is left alone in both directions, and the reason is
        what makes that checkable: ``head mode`` is written only on a row that was actually
        offered, and a row is restored only from that reason. So switching head mode off cannot
        offer a tool the person switched off by hand, an unclassified tool, or one a gate refused
        — each keeps its own sentence beside its switch, which is the same rule ADR-068 fixed for
        the per-tool switch.
        """
        rows = self._rows.get(server, {})
        if not rows:
            return ()
        blocked = self._head_blocks(server)
        problems: list[str] = []
        for remote, row in rows.items():
            name = f"{server}_{remote}"
            if blocked:
                if not row.offered:
                    continue
                self._withdraw(server, name)
                row.offered = False
                row.reason = "head mode"
                continue
            if row.reason != "head mode":
                continue
            if not row.enabled:
                # Switched off by hand while it was hidden. That decision outranks the chip, and the
                # row says so now that the chip has moved out of the way.
                row.reason = "off"
                continue
            held = self._held.get(server, {}).get(remote)
            if held is None:  # pragma: no cover - a row with this reason always has a spec
                continue
            spec, validator = held
            owner = self._name_owner(name, server)
            if owner is not None:
                row.offered = False
                row.reason = "name collision"
                problems.append(_collision_problem(server, remote, owner))
                continue
            self._by_server.setdefault(server, {})[name] = spec
            self._validators[name] = validator
            self._schemas[name] = spec.input_schema
            row.offered = True
            row.reason = ""
        return tuple(problems)

    def _withdraw(self, server: str, qualified: str) -> None:
        """Take one built spec out of the offer, keeping it in the pool a switch re-offers from.

        The spec stays in :attr:`_held`: a tool the chip hides has not stopped existing, and the
        whole point of holding it is that putting it back costs no round trip to the server.
        """
        self._by_server.get(server, {}).pop(qualified, None)
        self._validators.pop(qualified, None)
        self._schemas.pop(qualified, None)

    def _note(self, problems: Iterable[str]) -> None:
        """File a problem line found outside an advertisement, once each, and say it out loud."""
        for problem in problems:
            if problem not in self._problems:
                self._problems.append(problem)
                log.warning("mcp registry: %s", problem)

    def register_local(self, specs: Iterable[ToolSpec]) -> tuple[str, ...]:
        """Adopt the tools this build implements itself, under the same gate as a server's.

        A built-in tool is not a safer tool. It carries a schema, an effect and a policy
        decision exactly like one that came from a subprocess, and it is validated by the
        same code before it runs — because the alternative is a code path that skips the
        checks on the grounds that the code is ours, which is the hole this file exists to
        close. The specs come pre-classified because *we* are the ones who classified them,
        in this file's own terms, and the effect is a decision in a source file rather than
        a default that quietly widened.
        """
        problems: list[str] = []
        for spec in specs:
            try:
                validator = compile_schema(spec.input_schema)
            except InvalidSchema as exc:
                problems.append(f"{LOCAL_SERVER}: {spec.name} — {exc}")
                continue
            self._local[spec.name] = spec
            self._validators[spec.name] = validator
            self._schemas[spec.name] = spec.input_schema
        self._problems = [p for p in self._problems if not p.startswith(f"{LOCAL_SERVER}: ")]
        self._problems.extend(problems)
        for problem in problems:
            log.warning("built-in registry: %s", problem)
        log.info("built-in registry: %d built-in tool(s) offered", len(self._local))
        return tuple(problems)

    def problems(self) -> tuple[str, ...]:
        return tuple(self._problems)

    # ---------------------------------------------------------------------- queries

    def tools(self) -> tuple[ToolSpec, ...]:
        return tuple(
            chain(
                (spec for specs in self._by_server.values() for spec in specs.values()),
                self._local.values(),
            )
        )

    def rows(self, server: str | None = None) -> tuple[ToolRow, ...]:
        """Every advertised tool, offered or refused, sorted — what the panel draws (ADR-068)."""
        named = [server] if server is not None else sorted(self._rows)
        found: list[ToolRow] = []
        for name in named:
            found.extend(self._rows.get(name, {}).values())
        return tuple(sorted(found, key=lambda r: (r.server, r.remote_name)))

    def row_for(self, qualified: str) -> ToolRow | None:
        """The row for a qualified tool name, whether or not it is on the offer.

        The runner asks this when a call names a tool that is not offered, so it can tell the
        model the truth — the person switched it off — rather than "unknown tool", which invites
        it to try another spelling of the same thing and reads like a typo in its own request.
        """
        for rows in self._rows.values():
            for row in rows.values():
                if f"{row.server}_{row.remote_name}" == qualified:
                    return row
        return None

    def resolve(self, name: str) -> ToolSpec | None:
        local = self._local.get(name)
        if local is not None:
            return local
        for specs in self._by_server.values():
            spec = specs.get(name)
            if spec is not None:
                return spec
        return None

    def openai_tools(self) -> list[dict[str, Any]]:
        """The tool list for ``GenerationParams.tools``.

        The server's own schema is passed through untouched: it is the only description of
        the arguments that is not our guess, and rewriting it would be a claim about a tool
        we did not make.
        """
        return [
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description[:1_024],
                    "parameters": dict(spec.input_schema) or {"type": "object", "properties": {}},
                },
            }
            for spec in sorted(self.tools(), key=lambda s: s.name)
        ]

    def describe(self) -> list[dict[str, Any]]:
        return [spec.describe() for spec in sorted(self.tools(), key=lambda s: s.name)]

    # -------------------------------------------------------------------- validation

    def argument_errors(self, spec: ToolSpec, arguments: dict[str, Any]) -> list[str]:
        """Every way these arguments fail the schema this server published."""
        validator = self._validators.get(spec.name)
        if validator is None:  # pragma: no cover - a spec always comes from this registry
            return ["this tool has no compiled schema"]
        errors = argument_errors(arguments, validator)
        extras = unknown_arguments(arguments, self._schemas.get(spec.name))
        if extras:
            errors.append(
                "arguments this tool's schema forbids: " + ", ".join(extras)
            )
        return errors


# Truncation of a result happens in ``agent/tools.py``, where the limit is a live setting;
# a second copy of that rule here would be a second place to be wrong.
