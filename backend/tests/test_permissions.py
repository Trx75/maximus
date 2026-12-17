"""What an effect means for whether a call runs, and how a person answers when one asks.

Two things are under test here, and they are different. The policy is a table: it must be
predictable, and the stricter rule must always win. The ledger is a question with a
deadline: it must never turn silence into consent, and a decision that arrives after the
deadline must resolve nothing.

The second is the one that matters most. A confirmation that runs because nobody was there
to stop it is not a permission system — it is a permission theatre.
"""

from __future__ import annotations

import asyncio

import pytest

from maximus.mcp.registry import ToolSpec
from maximus.permissions.approvals import MAX_PENDING, ApprovalLedger
from maximus.permissions.policy import (
    EFFECT_DEFAULTS,
    EFFECTS,
    Effect,
    Policy,
    decide_effect,
)


def spec(
    name: str,
    effect: Effect,
    *,
    server: str = "playwright",
    confirm_first: bool = False,
    confirm_reason: str = "",
) -> ToolSpec:
    remote = name.removeprefix(f"{server}_")
    return ToolSpec(
        name=name,
        server=server,
        remote_name=remote,
        description=f"the {remote} tool",
        effect=effect,
        confirm_first=confirm_first,
        confirm_reason=confirm_reason,
    )


# ---------------------------------------------------------------------------- policy


@pytest.mark.parametrize("effect", EFFECTS)
def test_every_effect_has_a_default_and_a_reason_that_explains_it(effect: Effect):
    decision, reason = Policy().decide(spec("playwright_browser_x", effect))
    assert decision == EFFECT_DEFAULTS[effect]
    assert reason, "an approval card with no reason is a question with no context"


def test_the_defaults_are_the_three_tiers_the_adr_promises():
    assert EFFECT_DEFAULTS["read-only"] == "allow"
    assert EFFECT_DEFAULTS["reversible-write"] == "allow"
    assert EFFECT_DEFAULTS["destructive"] == "confirm"
    assert EFFECT_DEFAULTS["code-execution"] == "deny"
    assert EFFECT_DEFAULTS["unclassified"] == "deny"


def test_the_stricter_rule_always_wins_when_a_name_is_in_two_lists():
    """A user who writes a name twice gets the safe reading, not the one that runs code.

    This is the only ordering question the table has, and answering it the other way would
    mean a mistake in a config file costs a click instead of costing nothing.
    """
    tool = spec("playwright_browser_handle_dialog", "destructive")
    both = Policy(
        allow=("playwright_browser_handle_dialog",),
        deny=("playwright_browser_handle_dialog",),
    )
    assert both.decide(tool)[0] == "deny"

    confirm_and_allow = Policy(
        allow=("playwright_browser_handle_dialog",), confirm=("playwright_browser_handle_dialog",)
    )
    assert confirm_and_allow.decide(tool)[0] == "confirm"


def test_a_code_execution_tool_runs_only_when_named_exactly():
    """The opt-in is a written name in a file, not a click in a moment of hurry."""
    evaluate = spec("playwright_browser_evaluate", "code-execution")
    assert Policy().decide(evaluate)[0] == "deny"
    assert "explicit opt-in" in Policy().decide(evaluate)[1]
    assert Policy(allow=("playwright_browser_evaluate",)).decide(evaluate)[0] == "allow"


def test_a_glob_can_widen_or_narrow_and_matches_both_spellings():
    """A rule may name ``playwright_browser_*`` or the server's own short name."""
    navigate = spec("playwright_browser_navigate", "reversible-write")
    assert Policy(deny=("playwright_browser_*",)).decide(navigate)[0] == "deny"
    assert Policy(deny=("browser_navigate*",)).decide(navigate)[0] == "deny"
    # A glob that does not match leaves the default alone.
    assert Policy(deny=("puppeteer_*",)).decide(navigate)[0] == "allow"
    # A bare ``*`` is a trailing glob, so it matches everything. That is a decision someone
    # wrote in a file they can read, and the direction it errs in is the safe one: as a deny
    # rule it stops every call, and as an allow rule it is still bounded by the registry,
    # which never offers a tool it has not classified.
    assert Policy(deny=("*",)).decide(navigate)[0] == "deny"


def test_a_reversible_tool_that_sends_something_off_the_machine_is_still_confirmed():
    """Undoing a click is free; un-sending a file is not. The one deliberate disagreement."""
    upload = spec(
        "playwright_browser_file_upload",
        "reversible-write",
        confirm_first=True,
        confirm_reason=(
            "this call sends the contents of a local file to a page outside this machine"
        ),
    )
    decision, reason = Policy().decide(upload)
    assert decision == "confirm"
    assert "outside this machine" in reason

    # An explicit allow outranks the flag: the user read the flag and said yes in advance.
    assert Policy(allow=("playwright_browser_file_upload",)).decide(upload)[0] == "allow"


def test_decide_effect_falls_back_when_a_flag_has_no_reason():
    reversible = spec("playwright_browser_x", "reversible-write", confirm_first=True)
    decision, reason = decide_effect(reversible)
    assert decision == "confirm"
    assert reason == "this call sends something outside the machine"


def test_an_unclassified_tool_is_refused_because_nobody_said_what_it_does():
    decision, reason = Policy().decide(spec("playwright_browser_mystery", "unclassified"))
    assert decision == "deny"
    assert "nobody has said" in reason


# -------------------------------------------------------------------------- approvals


async def test_an_allowed_approval_lets_the_wait_finish():
    ledger = ApprovalLedger()
    request = ledger.open(
        approval_id="ap1",
        tool="playwright_browser_handle_dialog",
        server="playwright",
        effect="destructive",
        args_summary="accept=true",
        reason="the effect may not be undoable",
        timeout_s=5.0,
    )
    assert request is not None
    assert ledger.pending() == ("ap1",)

    async def answer() -> None:
        await asyncio.sleep(0.01)
        assert ledger.decide("ap1", "allow") is True

    task = asyncio.create_task(answer())
    result = await ledger.wait(request)
    await task

    assert (result.granted, result.kind) == (True, "allowed")
    assert ledger.pending() == (), "a resolved question stops being answerable"


async def test_a_denied_approval_reports_the_denial_as_its_own_kind():
    ledger = ApprovalLedger()
    request = ledger.open(
        approval_id="ap1",
        tool="playwright_browser_handle_dialog",
        server="playwright",
        effect="destructive",
        args_summary="",
        reason="",
        timeout_s=5.0,
    )
    assert request is not None

    async def answer() -> None:
        await asyncio.sleep(0.01)
        ledger.decide("ap1", "deny")

    task = asyncio.create_task(answer())
    result = await ledger.wait(request)
    await task
    assert (result.granted, result.kind) == (False, "denied")
    assert "denied" in result.why


async def test_silence_denies_and_says_so_as_an_expiry_rather_than_a_no():
    """The timeout is the security property, and the UI has to tell the two apart.

    "The user said no" and "nobody was there" are different sentences, and a card that
    shows the first when the second happened would teach the user that their silence is
    being read as refusal — which is exactly the misunderstanding a confirmation exists to
    avoid.
    """
    ledger = ApprovalLedger()
    request = ledger.open(
        approval_id="ap1",
        tool="playwright_browser_handle_dialog",
        server="playwright",
        effect="destructive",
        args_summary="",
        reason="",
        timeout_s=0.05,
    )
    assert request is not None
    result = await ledger.wait(request)
    assert (result.granted, result.kind) == (False, "expired")
    assert "no answer within" in result.why
    assert ledger.pending() == ()


async def test_a_click_that_arrives_after_the_deadline_resolves_nothing():
    """The worst reading of a late "allow" is to run the call the user was too slow to stop.

    The card is gone, the turn has moved on, and running the call now would act on a
    decision the backend had already given up waiting for.
    """
    ledger = ApprovalLedger()
    request = ledger.open(
        approval_id="ap1",
        tool="playwright_browser_handle_dialog",
        server="playwright",
        effect="destructive",
        args_summary="",
        reason="",
        timeout_s=0.05,
    )
    assert request is not None
    await ledger.wait(request)
    assert ledger.decide("ap1", "allow") is False


def test_an_id_that_was_never_asked_is_refused_not_ignored():
    """The UI needs to know its card did nothing, and why."""
    ledger = ApprovalLedger()
    assert ledger.decide("ap-nope", "allow") is False


async def test_cancelling_the_turn_closes_the_card_and_propagates():
    """A cancelled turn must not be held open by a card someone can still click."""
    ledger = ApprovalLedger()
    request = ledger.open(
        approval_id="ap1",
        tool="playwright_browser_handle_dialog",
        server="playwright",
        effect="destructive",
        args_summary="",
        reason="",
        timeout_s=5.0,
    )
    assert request is not None
    waiter = asyncio.create_task(ledger.wait(request))
    await asyncio.sleep(0.01)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert ledger.pending() == ()
    assert ledger.decide("ap1", "allow") is False


async def test_shutdown_denies_everything_still_open():
    """A process that exits with a card open must not park a turn on a future nobody resolves."""
    ledger = ApprovalLedger()
    requests = [
        ledger.open(
            approval_id=f"ap{i}",
            tool="playwright_browser_handle_dialog",
            server="playwright",
            effect="destructive",
            args_summary="",
            reason="",
            timeout_s=5.0,
        )
        for i in range(3)
    ]
    waiters = [asyncio.create_task(ledger.wait(r)) for r in requests if r is not None]
    await asyncio.sleep(0.01)
    ledger.cancel_all()
    results = await asyncio.gather(*waiters)
    assert all((not r.granted) and r.kind == "denied" for r in results)
    assert ledger.pending() == ()
    # The *reason* matters as much as the denial: a model told "the user denied it" when the
    # process was shutting down will explain a refusal the user never made.
    assert all("shutting down" in r.why for r in results), [r.why for r in results]


async def test_a_wait_cut_short_after_a_shutdown_reason_keeps_nothing_behind():
    """The reason a closing process recorded belongs to the wait, not to the ledger.

    A wait that ends by cancellation never reaches the line that reads the reason, and an entry
    left in the ledger after that is a sentence attached to an id nobody will ever ask about
    again — the kind of leak that is invisible from the public surface, which is why this test
    looks at the dictionary itself.
    """
    ledger = ApprovalLedger()
    request = ledger.open(
        approval_id="ap1",
        tool="playwright_browser_handle_dialog",
        server="playwright",
        effect="destructive",
        args_summary="",
        reason="",
        timeout_s=5.0,
    )
    assert request is not None
    waiter = asyncio.create_task(ledger.wait(request))
    await asyncio.sleep(0.01)
    ledger.cancel_all("the backend is shutting down")
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert ledger.pending() == ()
    assert ledger._closed_reasons == {}


async def test_the_ledger_refuses_to_ask_when_there_is_no_room():
    """More than a handful of open cards means something is wrong, and a new one hides old ones."""
    ledger = ApprovalLedger()
    for i in range(MAX_PENDING):
        assert ledger.open(
            approval_id=f"ap{i}",
            tool="playwright_browser_handle_dialog",
            server="playwright",
            effect="destructive",
            args_summary="",
            reason="",
            timeout_s=5.0,
        ) is not None
    assert (
        ledger.open(
            approval_id="overflow",
            tool="playwright_browser_handle_dialog",
            server="playwright",
            effect="destructive",
            args_summary="",
            reason="",
            timeout_s=5.0,
        )
        is None
    )


async def test_the_same_id_cannot_be_opened_twice():
    """Two questions with one answer id would make a click ambiguous."""
    ledger = ApprovalLedger()
    first = ledger.open(
        approval_id="ap1",
        tool="playwright_browser_handle_dialog",
        server="playwright",
        effect="destructive",
        args_summary="",
        reason="",
        timeout_s=5.0,
    )
    second = ledger.open(
        approval_id="ap1",
        tool="playwright_browser_click",
        server="playwright",
        effect="reversible-write",
        args_summary="",
        reason="",
        timeout_s=5.0,
    )
    assert first is not None
    assert second is None


# ------------------------------------------------------------------- session grants


async def test_a_session_answer_answers_this_card_and_grants_the_tool_it_was_about():
    """The card in front of the user is the only thing a grant can be about.

    The tool name is read off the pending request, never off the answer, so there is no wire
    message that says "grant X" for an X the user was never shown.
    """
    ledger = ApprovalLedger()
    request = ledger.open(
        approval_id="ap1",
        tool="playwright_browser_handle_dialog",
        server="playwright",
        effect="destructive",
        args_summary="accept=true",
        reason="the effect may not be undoable",
        timeout_s=5.0,
    )
    assert request is not None

    async def answer() -> None:
        await asyncio.sleep(0.01)
        assert ledger.decide("ap1", "allow_session") is True

    task = asyncio.create_task(answer())
    result = await ledger.wait(request)
    await task

    # Answered, not deferred: the session answer resolves the card in front of the user.
    assert (result.granted, result.kind) == (True, "allowed")
    grants = ledger.grants()
    assert [(g.tool, g.effect) for g in grants] == [
        ("playwright_browser_handle_dialog", "destructive")
    ]


async def test_a_session_answer_on_a_card_that_is_already_gone_grants_nothing():
    """The case the timeout exists for.

    A user who clicks "for this session" on a card the backend stopped waiting for must not have
    opened a standing permission — the click is stale, and a grant that outlives the moment it was
    clicked is precisely the hole this button could become.
    """
    ledger = ApprovalLedger()
    assert ledger.decide("never-asked", "allow_session") is False
    assert ledger.grants() == ()


async def test_a_grant_is_one_exact_name_and_covers_nothing_else():
    """No prefix, no family, no glob — not even if a glob is what got stored."""
    ledger = ApprovalLedger()
    ledger.grant("playwright_browser_click", "reversible-write")
    assert ledger.is_granted("playwright_browser_click") is True
    for other in (
        "playwright_browser_click_at",  # a longer name with this one as its prefix
        "playwright_browser",  # the family
        "browser_click",  # the remote spelling, which is not what the gate resolves
    ):
        assert ledger.is_granted(other) is False

    ledger.grant("playwright_*", "reversible-write")
    assert ledger.is_granted("playwright_browser_type") is False, "a stored glob matches nothing"


async def test_a_grant_counts_the_calls_it_lets_through_and_can_be_taken_back():
    """A standing permission whose cost is invisible is a standing permission nobody revokes."""
    ledger = ApprovalLedger()
    ledger.grant("maximus_shell_run", "code-execution")
    assert ledger.note_use("maximus_shell_run") == 1
    assert ledger.note_use("maximus_shell_run") == 2
    assert [(g.tool, g.uses) for g in ledger.grants()] == [("maximus_shell_run", 2)]

    assert ledger.revoke("maximus_shell_run") is True
    assert ledger.is_granted("maximus_shell_run") is False
    assert ledger.revoke("maximus_shell_run") is False, "there was nothing left to take back"


async def test_granting_the_same_name_twice_is_not_two_grants():
    ledger = ApprovalLedger()
    ledger.grant("maximus_shell_run", "code-execution")
    ledger.grant("maximus_shell_run", "code-execution")
    assert len(ledger.grants()) == 1


async def test_grants_end_with_the_process_that_was_asked_for_them():
    """``clear_grants`` is what "for this session" means when a process is restarted in-process."""
    ledger = ApprovalLedger()
    ledger.grant("maximus_shell_run", "code-execution")
    ledger.cancel_all("the backend is shutting down")
    ledger.clear_grants()
    assert ledger.grants() == ()


def test_the_ledger_journals_the_acts_a_grant_undergoes():
    """ADR-194: the grant stays memory-only, but the ACT gets a witness.

    One row for the grant, none for a repeat of the same name (it is the same grant), one for
    a revoke, and nothing for a revoke that found nothing to take back. The ledger never
    learns what a store is — it is handed a sink.
    """
    events: list[tuple[str, str, str]] = []

    def record(event: str, tool: str, effect: str) -> None:
        events.append((event, tool, effect))

    ledger = ApprovalLedger(journal=record)
    ledger.grant("windows-mcp/Registry", "destructive")
    ledger.grant("windows-mcp/Registry", "destructive")
    assert ledger.revoke("windows-mcp/Registry") is True
    assert ledger.revoke("windows-mcp/Registry") is False
    assert events == [
        ("granted", "windows-mcp/Registry", "destructive"),
        ("revoked", "windows-mcp/Registry", "destructive"),
    ]


def test_a_journal_sink_that_fails_costs_neither_the_grant_nor_the_revocation():
    """A missing witness is logged, not survived by refusing the permission it would record:
    the grant lives in memory either way, and silently losing the row must not read as a
    denial — nor, by the same token, must a failed revoke."""

    def boom(*_args: str) -> None:
        msg = "the store is closed"
        raise RuntimeError(msg)

    ledger = ApprovalLedger(journal=boom)
    ledger.grant("windows-mcp/FileSystem", "destructive")
    assert ledger.is_granted("windows-mcp/FileSystem")
    assert ledger.revoke("windows-mcp/FileSystem") is True
    assert not ledger.is_granted("windows-mcp/FileSystem")
