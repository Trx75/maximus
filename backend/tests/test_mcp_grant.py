"""The pure half of the allow button: two spellings, one merge, and the deny check (ADR-108).

The socket half lives in ``test_server_ws.py``, where a real settings service and a real overlay
file are the point. What is pinned here is the arithmetic those tests would otherwise be trusting:
which string goes into which list, what happens to the entries that were already there, and whether
a rule written as a glob is seen by the check that refuses a grant it would overrule.

Each of those three has a way to be wrong that a round-trip test would miss. A spelling that only
one of the two gates accepts still writes a file and still repaints. A merge that replaces instead
of joining passes every single-grant test and loses a name the moment a person clicks twice. And a
deny check that matches only the exact qualified name would stage an allow entry under a
``playwright_*`` deny rule, repaint the row as allowed, and leave the tool refused.
"""

from __future__ import annotations

from maximus.mcp.grant import (
    allow_entry,
    matching_rule,
    merge,
    register_entry,
)


def test_each_list_gets_the_spelling_that_list_reads():
    """``register_tools`` is keyed by server, ``permissions.allow`` by the model-facing name.

    Not one name in both lists: the two tables answer different questions, and ``registry.py`` and
    ``policy.py`` match different fields. A single spelling would be accepted by one and silently
    ignored by the other, which is a grant that looks written and does nothing.
    """

    assert register_entry("playwright", "browser_evaluate") == "playwright:browser_evaluate"
    assert allow_entry("playwright", "browser_evaluate") == "playwright_browser_evaluate"


def test_a_server_name_with_an_underscore_still_splits_the_right_way():
    """The qualified register entry keeps the server name whole, which the allow entry cannot.

    ``permissions.allow`` is matched against a name this build assembled, not parsed back apart, so
    an underscore inside a server name costs nothing here — and it is the reason the command carries
    the server and the remote name separately rather than the qualified one.
    """

    assert register_entry("windows-mcp", "PowerShell") == "windows-mcp:PowerShell"
    assert allow_entry("windows-mcp", "PowerShell") == "windows-mcp_PowerShell"


def test_a_grant_joins_the_list_and_keeps_every_other_entry_in_order():
    """One entry added at the end, the rest untouched.

    A settings patch replaces a whole list, so this merge is the only thing standing between "allow
    this tool" and "allow this tool and forget the two you allowed last month".
    """

    before = ("playwright:browser_run_code_unsafe", "worker:run_command")
    assert merge(before, "playwright:browser_evaluate", True) == (
        "playwright:browser_run_code_unsafe",
        "worker:run_command",
        "playwright:browser_evaluate",
    )


def test_granting_a_name_that_is_already_there_does_not_write_it_twice():
    """Idempotence, because the file is read by two gates and a duplicate is noise at best.

    The handler refuses this case before it gets here; this is the second line of defence, and the
    one that holds if a caller arrives that forgot the check.
    """

    assert merge(("playwright:browser_evaluate",), "playwright:browser_evaluate", True) == (
        "playwright:browser_evaluate",
    )


def test_a_revocation_takes_out_one_name_and_leaves_the_others():
    """Removing one name must not remove the list.

    The revoke path is the one a person reaches for when they change their mind about a single tool,
    and a revoke that emptied the table would be a destructive action wearing a quiet label.
    """

    before = ("playwright:browser_evaluate", "worker:run_command")
    assert merge(before, "playwright:browser_evaluate", False) == ("worker:run_command",)
    assert merge(("worker:run_command",), "playwright:browser_evaluate", False) == (
        "worker:run_command",
    )


def test_a_deny_rule_is_found_whichever_way_it_was_written():
    """The four shapes a person can write in ``[permissions].deny``, and all four are seen.

    ``Policy.decide`` tries ``deny`` before ``allow``, so any rule that speaks for this tool makes
    an allow entry inert. The grant check has to use the same three tests the policy uses — exact
    against the model-facing name, exact against the name the server advertises, then a trailing
    ``*`` against either — or the panel offers a button whose effect the next launch undoes.
    """

    for rule in (
        "playwright_browser_evaluate",
        "browser_evaluate",
        "playwright_*",
        "browser_*",
    ):
        assert matching_rule(("web_search", rule), "playwright", "browser_evaluate") == rule, rule


def test_an_unrelated_rule_is_not_mistaken_for_one():
    """A deny rule for a different tool is not a reason to refuse this one.

    The other half of the check: refusing a grant that would have worked is the same class of
    defect as staging one that would not, and the panel would have no way to tell the person which
    happened.
    """

    assert matching_rule(("playwright_browser_navigate", "browser_run_*"), "playwright", "x") == ""
    assert matching_rule((), "playwright", "browser_evaluate") == ""
