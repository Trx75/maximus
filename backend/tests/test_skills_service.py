"""The service that holds the skills surface: the files, the socket's commands, one model call.

Three things have to agree about skills — the disk, the runtime's injected block and the panel —
and this object is where they meet, so the tests are about the agreement rather than about the
store (``test_skills_store.py``) or the prompt (``test_skills_distiller.py``):

* **Every mutation repaints every window.** A create, an edit, a switch and a delete each publish
  the whole surface, and the frame is a *state* frame: the bus refuses to buffer it, because a
  reconnecting window gets a fresh one from ``session.hello`` and an old paint arriving afterwards
  would be a lie about what is in effect.
* **A refusal says why.** A bad prompt, an id that is not there and a busy inference slot each
  produce a ``skills.rejected`` sentence, and nothing on disk changes.
* **A proposal is a question, not a record.** It is published unreplayed, it is not in the surface,
  and confirming it is an ordinary ``skill.create`` — so after a distillation the store still holds
  exactly the skills it held before.
* **A download is not an activation.** A fetched skill is written switched off, an update that
  changed its text switches it off again, and an update that would overwrite words the person wrote
  is refused. The fetcher here is a stub over the real class, so these are the service's decisions,
  not the third-party program's — the program itself is in ``test_skills_downloads.py``.

The frames are watched by subscribing *before* the call: reading the replay buffer afterwards would
see nothing for a state frame and would prove the opposite of what it looks like.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from maximus.config import AppConfig, SkillsConfig
from maximus.events import SkillProposal, SkillSearchResult
from maximus.llm.types import ContentDelta, GenerationParams, StreamEvent
from maximus.server.bus import EventBus, Subscription
from maximus.skills import SkillsService, SkillStore
from maximus.skills.downloads import DownloadError, Fetched, SkillFetcher
from maximus.store.conversations import ConversationStore
from maximus.store.db import connect, migrate
from tests.conftest import FAKE_MODEL, FakeProvider

PROPOSAL = {
    "name": "Review before merging",
    "summary": "The conversation was about unreviewed diffs; this is the rule that came out of it.",
    "prompt": "Before summarising a change, read the diff and list what it touches.",
}


class Watch:
    """Frames as they are published."""

    def __init__(self, bus: EventBus) -> None:
        self._sub: Subscription = bus.subscribe(replay_from=bus.last_seq)

    def frames(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        while not self._sub.queue.empty():
            out.append(self._sub.queue.get_nowait().model_dump(mode="json"))
        return out

    def types(self) -> list[str]:
        return [frame["type"] for frame in self.frames()]

    def last(self, event_type: str) -> dict[str, Any]:
        # Sliced rather than ``reversed(...)``: mypy gives up on a reversed list of dicts and hands
        # back ``Any``, which would make every ``frame["payload"]["..."]`` below unchecked.
        for frame in self.frames()[::-1]:
            if frame["type"] == event_type:
                return frame
        raise AssertionError(f"no {event_type} frame; saw {self.types()}")

    def buffered(self, bus: EventBus) -> list[str]:
        """What the bus would hand a reconnecting window — which must not include state."""
        return [event.type for event in bus.subscribe(replay_from=0).replay]


def service_at(
    tmp_path: Path,
    bus: EventBus,
    *,
    provider: FakeProvider | None = None,
    config: SkillsConfig | None = None,
    slot_busy: Callable[[], bool] | None = None,
    fetcher: SkillFetcher | None = None,
) -> SkillsService:
    """A service over a real directory and a real conversation store, both made here."""
    return service_over(
        store_at(tmp_path),
        tmp_path,
        bus,
        provider=provider,
        config=config,
        slot_busy=slot_busy,
        fetcher=fetcher,
    )


def service_over(
    conversations: ConversationStore | None,
    tmp_path: Path,
    bus: EventBus,
    *,
    provider: FakeProvider | None = None,
    config: SkillsConfig | None = None,
    slot_busy: Callable[[], bool] | None = None,
    fetcher: SkillFetcher | None = None,
) -> SkillsService:
    """The same, over a conversation store the test already holds.

    The distillation tests need that: they assert on rows they appended, so the store the service
    reads has to be the store they wrote. ``None`` is the other real case — a build with no
    conversation store at all.

    ``fetcher`` follows the same rule as the conversation store: ``None`` is a real case, the build
    that has no fetcher on this machine, and the download tests pass a stub.
    """
    store = SkillStore(tmp_path / "skills")
    store.load()
    return SkillsService(
        store=store,
        config=config or SkillsConfig(),
        provider=provider or FakeProvider([]),
        params=GenerationParams(model=FAKE_MODEL, max_tokens=2_048),
        conversations=conversations,
        slot_busy=slot_busy or (lambda: False),
        bus=bus,
        fetcher=fetcher,
    )


class StubFetcher(SkillFetcher):
    """A fetcher that answers from memory instead of from a repository.

    Subclassed from the real class rather than duck-typed, on purpose: the service is then exercised
    against the real signatures, and a stub that drifted from ``SkillFetcher`` fails the type check
    instead of passing a broken call site. The inherited parts are the ones that hold no I/O —
    ``same_hash``, ``staging_for``, ``discard`` — so those keep being tested for real.
    """

    def __init__(self, tmp_path: Path, *, available: bool = True) -> None:
        base = AppConfig()
        super().__init__(
            base.model_copy(
                update={"paths": base.paths.model_copy(update={"data_dir": tmp_path})}
            )
        )
        self._available = available
        self.problem = (
            ""
            if available
            else "no skill fetcher on this machine — looked for skills/bin/cli.mjs in two places"
        )
        self.results: tuple[SkillSearchResult, ...] = ()
        self.note = ""
        self.fetched: Fetched | None = None
        self.error: Exception | None = None
        #: Every fetch the service asked for, in order — the test that a refusal cost nothing
        #: asks it, and so does the one that a second click did not clone twice.
        self.calls: list[tuple[str, str]] = []
        #: Every search the service asked for, with the publisher it was narrowed to. The page the
        #: person sees claims it came from that publisher, so the claim has to be checked at the
        #: point where it would be wrong: the call that goes out.
        self.searches: list[tuple[str, str]] = []
        #: What each skill's installed copy says, which is what an update compares against.
        self.installed: dict[str, str] = {}
        self.promoted: list[str] = []
        self.forgotten: list[str] = []

    @property
    def available(self) -> bool:
        return self._available

    def describe(self) -> str:
        return "skills@1.7.4 (stub)" if self._available else self.problem

    async def search(
        self, query: str, owner: str = ""
    ) -> tuple[tuple[SkillSearchResult, ...], str]:
        self.searches.append((query, owner))
        # A real search always suspends — it is a subprocess. The one-at-a-time rule and the
        # "searching…" flag are only tested if the loop gets a turn before the answer lands.
        await asyncio.sleep(0)
        if self.error is not None:
            raise self.error
        return self.results, self.note

    async def fetch(self, source: str, skill: str, staging: Path) -> Fetched:
        self.calls.append((source, skill))
        # A real fetch always suspends — it is a subprocess. Without this the stub would finish
        # before the event loop looked at the second click, and the one-at-a-time rule would be
        # untestable rather than tested.
        await asyncio.sleep(0)
        if self.error is not None:
            raise self.error
        assert self.fetched is not None, "the test forgot to say what the repository contained"
        return self.fetched

    def read_fetched(self, staging: Path) -> str:
        return self.installed.get(staging.name, "")

    def promote(self, staging: Path, skill_id: str) -> Path:
        assert self.fetched is not None
        self.promoted.append(skill_id)
        self.installed[skill_id] = self.fetched.prompt
        return self.staging_for(skill_id)

    def forget(self, skill_id: str) -> bool:
        self.forgotten.append(skill_id)
        return self.installed.pop(skill_id, None) is not None


class PromoteFails(StubFetcher):
    """A fetcher whose move onto the disk fails — a read-only directory, a held file, a full drive.

    ``after`` lets the first few promotes through: an update has to have an installed skill before
    it has anything to update, and the failure under test is the second move, not the first.
    """

    def __init__(self, tmp_path: Path, *, after: int = 0) -> None:
        super().__init__(tmp_path)
        self._after = after

    def promote(self, staging: Path, skill_id: str) -> Path:
        self.promoted.append(skill_id)
        if len(self.promoted) <= self._after:
            return super().promote(staging, skill_id)
        msg = f"[Errno 13] permission denied while filing {skill_id}"
        raise PermissionError(msg)


def fetched_from(
    upstream: str = "review-diff",
    *,
    hash_: str = "a" * 64,
    prompt: str = "read the diff",
) -> Fetched:
    return Fetched(
        upstream=upstream,
        name="Review the diff",
        summary="From microsoft/azure-skills.",
        prompt=prompt,
        hash=hash_,
        extra_files=1,
    )


def store_at(tmp_path: Path) -> ConversationStore:
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    return ConversationStore(conn)


def answered(payload: object, **kwargs: object) -> FakeProvider:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    events: list[StreamEvent] = [ContentDelta(text=text)]
    return FakeProvider(events, **kwargs)  # type: ignore[arg-type]


# ------------------------------------------------------------------- mutations repaint everyone


def test_a_skill_created_from_the_panel_reaches_the_socket_as_one_whole_surface(bus, tmp_path):
    service = service_at(tmp_path, bus)
    watch = Watch(bus)

    skill = service.create(name="Tidy diffs", prompt="Show the diff before the summary.")
    assert skill is not None

    paint = watch.last("skills.state")["payload"]
    assert paint["counts"] == {
        "skills": 1,
        "enabled": 1,
        "from_conversation": 0,
        "downloaded": 0,
        "broken": 0,
    }
    assert paint["enabled"] is True, "the machine-wide switch travels, or the panel cannot say why"
    assert paint["dir"] == str(tmp_path / "skills")
    assert [(row["name"], row["prompt"]) for row in paint["skills"]] == [
        ("Tidy diffs", "Show the diff before the summary.")
    ]
    assert (paint["injected"], paint["omitted"]) == (1, 0)
    assert skill.id == paint["skills"][0]["id"]


def test_a_state_frame_is_never_buffered_for_a_reconnect(bus, tmp_path):
    """A window that reconnects gets ``skills.state`` from ``session.hello``.

    A buffered older paint arriving after the fresh one would leave two surfaces disagreeing with no
    hint which is stale — which for skills means two different answers to "is this switched on?".
    The bus enforces this for the type, so it holds however the caller spells ``replay``.
    """
    service = service_at(tmp_path, bus)
    watch = Watch(bus)
    service.create(name="one", prompt="a prompt")
    service.update(next(iter(service.store.skills())).id, enabled=False)

    assert watch.types().count("skills.state") == 2, "both mutations painted"
    assert watch.buffered(bus) == [], "and neither paint is queued up for the next window"


def test_a_switch_and_an_edit_repaint_rather_than_patch(bus, tmp_path):
    service = service_at(tmp_path, bus)
    skill = service.create(name="review", prompt="read the diff")
    assert skill is not None
    watch = Watch(bus)

    service.update(skill.id, enabled=False)
    off = watch.last("skills.state")["payload"]
    assert off["skills"][0]["enabled"] is False
    assert off["counts"]["enabled"] == 0
    assert (off["injected"], off["omitted"]) == (0, 0), "a switched-off skill is not in the turn"

    service.update(skill.id, prompt="read the diff and the tests")
    edited = watch.last("skills.state")["payload"]
    assert edited["skills"][0]["prompt"] == "read the diff and the tests"
    assert edited["skills"][0]["enabled"] is False, "the switch was not part of the patch"


def test_a_delete_removes_the_row_from_every_window(bus, tmp_path):
    service = service_at(tmp_path, bus)
    skill = service.create(name="temporary", prompt="used once")
    assert skill is not None
    watch = Watch(bus)

    assert service.delete(skill.id) is True
    assert watch.last("skills.state")["payload"]["counts"]["skills"] == 0
    assert not (tmp_path / "skills" / f"{skill.id}.json").exists()


def test_a_hand_edit_in_the_directory_shows_up_on_a_refresh_without_a_restart(bus, tmp_path):
    service = service_at(tmp_path, bus)
    skill = service.create(name="before", prompt="the old instruction")
    assert skill is not None
    path = tmp_path / "skills" / f"{skill.id}.json"
    path.write_text(
        json.dumps({**skill.as_file(), "name": "after", "enabled": False}), encoding="utf-8"
    )

    watch = Watch(bus)
    service.list_skills()
    paint = watch.last("skills.state")["payload"]
    assert paint["skills"][0]["name"] == "after"
    assert paint["counts"]["enabled"] == 0


# ------------------------------------------------------------------------- refusals say why


def test_a_skill_without_a_prompt_is_refused_in_words_and_nothing_is_written(bus, tmp_path):
    service = service_at(tmp_path, bus)
    watch = Watch(bus)

    assert service.create(name="empty", prompt="   ") is None
    refused = watch.last("skills.rejected")["payload"]
    assert "needs a prompt" in refused["reason"]
    assert refused["fields"] == ["prompt"]
    assert watch.types().count("skills.state") == 0, "a refusal must not repaint anything"
    assert service.store.skills() == []


def test_an_id_that_is_not_there_is_answered_with_what_it_might_have_been(bus, tmp_path):
    """The interesting case is a file that exists but would not load.

    An edit applied to a guess about it would rewrite the file and lose whatever was in it, so the
    answer is a refusal that points at the panel's list of unreadable files.
    """
    service = service_at(tmp_path, bus)
    watch = Watch(bus)

    assert service.update("skill_0000000000000009", name="nobody") is None
    refused = watch.last("skills.rejected")["payload"]
    assert "skill_0000000000000009" in refused["reason"]
    assert "could not" in refused["reason"]

    assert service.delete("skill_0000000000000009") is False
    assert "no skill with id" in watch.last("skills.rejected")["payload"]["reason"]


async def test_a_build_with_no_conversation_store_says_so_instead_of_proposing_nothing(
    bus, tmp_path
):
    service = service_over(None, tmp_path, bus)
    watch = Watch(bus)
    assert await service.distil() is None
    assert "no conversation store" in watch.last("skills.rejected")["payload"]["reason"]


# ------------------------------------------------------------------------ the model call


async def test_a_proposal_is_published_and_saves_nothing(bus, tmp_path):
    """The confirmation step in the brief, seen from the server side.

    Nothing is held on the server between the proposal and the confirmation: the panel answers with
    a plain ``skill.create`` carrying the text it was shown, so what the person approved and what
    gets written are the same bytes.
    """
    conversations = store_at(tmp_path)
    conversations.append(role="user", content="why is the migration slow?")
    conversations.append(role="assistant", content="because it re-opens the connection per row")
    provider = answered(PROPOSAL)
    service = service_over(conversations, tmp_path, bus, provider=provider)
    watch = Watch(bus)

    proposal = await service.distil()
    assert isinstance(proposal, SkillProposal)
    frame = watch.last("skills.proposal")["payload"]
    assert (frame["name"], frame["prompt"]) == (PROPOSAL["name"], PROPOSAL["prompt"])
    assert frame["summary"] == PROPOSAL["summary"]
    assert frame["conversation_id"] == conversations.active_conversation_id()
    assert frame["model"] == FAKE_MODEL
    assert "read 2 message(s)" in frame["note"]

    assert service.store.skills() == [], "a proposal is a question, and questions are not saved"
    assert "skills.proposal" not in watch.buffered(bus), "a later window is not asked to confirm it"
    assert "skills.state" not in watch.buffered(bus)

    # The confirmation is an ordinary create, carrying the text from the frame.
    created = service.create(
        name=frame["name"],
        prompt=frame["prompt"],
        summary=frame["summary"],
        source="conversation",
        conversation_id=frame["conversation_id"],
    )
    assert created is not None
    paint = watch.last("skills.state")["payload"]
    assert paint["counts"] == {
        "skills": 1,
        "enabled": 1,
        "from_conversation": 1,
        "downloaded": 0,
        "broken": 0,
    }
    assert paint["skills"][0]["conversation_id"] == frame["conversation_id"]


async def test_the_failed_rows_of_a_conversation_are_not_read_as_if_they_happened(bus, tmp_path):
    conversations = store_at(tmp_path)
    conversations.append(role="user", content="the real question")
    conversations.append(role="assistant", content="a call that errored", state="failed")
    conversations.append(role="assistant", content="the answer that arrived", state="cancelled")
    provider = answered(PROPOSAL)
    service = service_over(conversations, tmp_path, bus, provider=provider)

    assert await service.distil() is not None
    _system, user = provider.last_messages or []
    transcript = user.content or ""
    assert "the real question" in transcript
    assert "the answer that arrived" in transcript
    assert "a call that errored" not in transcript


async def test_a_distillation_while_the_slot_is_busy_is_refused_rather_than_queued(bus, tmp_path):
    """The person who holds the slot did not ask for a second model call to be waiting behind
    their turn."""
    conversations = store_at(tmp_path)
    conversations.append(role="user", content="hello")
    provider = answered(PROPOSAL)
    service = service_over(
        conversations, tmp_path, bus, provider=provider, slot_busy=lambda: True
    )
    watch = Watch(bus)

    assert await service.distil() is None
    assert provider.calls == 0
    assert "answering right now" in watch.last("skills.rejected")["payload"]["reason"]


async def test_pressing_the_button_twice_does_not_spend_the_slot_twice(bus, tmp_path):
    conversations = store_at(tmp_path)
    conversations.append(role="user", content="hello")
    provider = answered(PROPOSAL, delay_s=0.05)
    service = service_over(conversations, tmp_path, bus, provider=provider)
    watch = Watch(bus)

    first, second = await asyncio.gather(service.distil(), service.distil())
    assert first is not None and second is None
    assert provider.calls == 1, "one conversation, one model call"
    assert "already being read out" in watch.last("skills.rejected")["payload"]["reason"]
    assert await service.distil() is not None, "the flag is cleared, so the button works again"


async def test_a_distillation_that_fails_says_so_on_the_socket(bus, tmp_path):
    conversations = store_at(tmp_path)
    conversations.append(role="user", content="hello")
    provider = FakeProvider([], error=RuntimeError("strata is not listening"))
    service = service_over(conversations, tmp_path, bus, provider=provider)
    watch = Watch(bus)

    assert await service.distil() is None
    assert "strata is not listening" in watch.last("skills.rejected")["payload"]["reason"]
    assert watch.types().count("skills.proposal") == 0


async def test_a_distillation_of_an_empty_conversation_is_refused_before_the_model_is_called(
    bus, tmp_path
):
    conversations = store_at(tmp_path)
    provider = answered(PROPOSAL)
    service = service_over(conversations, tmp_path, bus, provider=provider)
    watch = Watch(bus)

    assert await service.distil() is None
    assert provider.calls == 0
    assert "nothing in it to read" in watch.last("skills.rejected")["payload"]["reason"]


# ------------------------------------------------------------- the budget the runtime honours


def test_a_live_budget_patch_repaints_what_is_injected(bus, tmp_path):
    """``[skills].max_context_chars`` is live, so the panel's numbers have to follow it.

    A panel that kept the old numbers would report a budget the process is not using, which is the
    difference between "your skill is on" and "your skill is on and actually reaching the model".
    """
    service = service_at(tmp_path, bus)
    service.create(name="short", prompt="be brief")
    service.create(name="long", prompt="y" * 500)
    watch = Watch(bus)

    assert watch.types() == [], "the creates painted before the watch started, not after"

    service.apply_config(SkillsConfig(max_context_chars=200))
    cut = watch.last("skills.state")["payload"]
    assert cut["max_context_chars"] == 200
    assert (cut["injected"], cut["omitted"]) == (0, 2), "the header alone does not fit in 200"

    service.apply_config(SkillsConfig(max_context_chars=32_000))
    room = watch.last("skills.state")["payload"]
    assert (room["injected"], room["omitted"]) == (2, 0)


def test_the_hook_the_runtime_asks_for_reads_the_live_budget_on_every_turn(bus, tmp_path):
    service = service_at(tmp_path, bus)
    service.create(name="one", prompt="a prompt")
    recall = service.context_hook()

    assert "## one" in recall()
    service.apply_config(SkillsConfig(max_context_chars=200))
    assert recall() == "", "a turn after the patch must not carry the old budget's block"


def test_the_hook_is_not_given_a_skill_that_is_switched_off(bus, tmp_path):
    service = service_at(tmp_path, bus)
    first = service.create(name="first", prompt="do this")
    second = service.create(name="second", prompt="do that as well")
    assert first is not None and second is not None
    service.update(second.id, enabled=False)

    recall = service.context_hook()
    block = recall()
    assert "## first" in block and "## second" not in block

    service.update(first.id, enabled=False)
    assert recall() == "", "with nothing activated there is no header either"


@pytest.mark.parametrize("switch", [True, False])
def test_the_surface_reports_the_switch_even_when_it_is_off(bus, tmp_path, switch):
    service = service_at(tmp_path, bus, config=SkillsConfig(enabled=switch))
    service.create(name="one", prompt="a prompt")
    paint = service.surface()
    assert paint.enabled is switch
    assert paint.injected == (1 if switch else 0)


# ---------------------------------------------------------------------------- downloading


async def test_a_search_publishes_what_the_index_named_and_touches_nothing(bus, tmp_path):
    fetcher = StubFetcher(tmp_path)
    fetcher.results = (
        SkillSearchResult(
            name="azure-prepare",
            source="microsoft/azure-skills",
            installs=567_000,
            page="https://skills.sh/microsoft/azure-skills/azure-prepare",
        ),
    )
    service = service_at(tmp_path, bus, fetcher=fetcher)
    watch = Watch(bus)

    await service.search("prepare")
    frame = watch.last("skills.search")["payload"]
    assert frame["query"] == "prepare"
    assert frame["results"][0]["source"] == "microsoft/azure-skills"
    assert frame["results"][0]["installs"] == 567_000, (
        "the install count is the index's own, and it travels because it is the only signal about "
        "how many other people are running this repository"
    )
    assert frame["truncated"] is False
    assert service.store.skills() == [], "a search is a question; it does not answer itself"
    assert "skills.state" not in watch.types(), "a search repaints nothing"
    assert "skills.search" not in watch.buffered(bus), (
        "a window that connects later is not shown somebody else's search results"
    )


async def test_a_page_full_of_results_is_reported_as_a_page(bus, tmp_path):
    """The index names at most twenty skills for any query, so twenty is not the whole answer."""
    fetcher = StubFetcher(tmp_path)
    fetcher.results = tuple(
        SkillSearchResult(name=f"skill-{index}", source="someone/skills") for index in range(20)
    )
    service = service_at(tmp_path, bus, fetcher=fetcher)
    watch = Watch(bus)

    await service.search("review")
    assert watch.last("skills.search")["payload"]["truncated"] is True


async def test_the_publisher_the_page_claims_is_the_publisher_that_was_asked_for(bus, tmp_path):
    """The frame repeats the publisher back so the panel can label the page it is showing.

    That label is a claim about where the list came from, so it is checked at the only place the
    claim could be false: the argument handed to the fetcher. A frame that named a publisher the
    index was never asked about would tell the person these rows are one person's work when the
    list was drawn from everybody's.
    """
    fetcher = StubFetcher(tmp_path)
    fetcher.results = (SkillSearchResult(name="azure-prepare", source="microsoft/azure-skills"),)
    service = service_at(tmp_path, bus, fetcher=fetcher)
    watch = Watch(bus)

    await service.search("prepare", "microsoft")
    assert fetcher.searches == [("prepare", "microsoft")]
    assert watch.last("skills.search")["payload"]["owner"] == "microsoft"

    await service.search("prepare")
    assert fetcher.searches[-1] == ("prepare", "")
    assert watch.last("skills.search")["payload"]["owner"] == "", (
        "an unfiltered page says so rather than leaving the previous publisher stuck to it"
    )


async def test_a_search_that_found_nothing_still_answers_with_the_reason(bus, tmp_path):
    fetcher = StubFetcher(tmp_path)
    fetcher.note = "nothing on the index matched 'zzqx'"
    service = service_at(tmp_path, bus, fetcher=fetcher)
    watch = Watch(bus)

    await service.search("zzqx")
    frame = watch.last("skills.search")["payload"]
    assert frame["results"] == []
    assert frame["note"] == "nothing on the index matched 'zzqx'", (
        "an empty panel and a panel that explains itself are not the same answer"
    )


async def test_a_search_on_a_machine_without_a_fetcher_says_what_is_missing(bus, tmp_path):
    service = service_at(tmp_path, bus)
    watch = Watch(bus)

    await service.search("anything")
    assert "no skill fetcher" in watch.last("skills.rejected")["payload"]["reason"]
    assert "skills.search" not in watch.types()


async def test_a_search_that_failed_says_so_rather_than_publishing_an_empty_list(bus, tmp_path):
    fetcher = StubFetcher(tmp_path)
    fetcher.error = DownloadError("the fetcher program is not a file on this machine")
    service = service_at(tmp_path, bus, fetcher=fetcher)
    watch = Watch(bus)

    await service.search("anything")
    assert "not a file" in watch.last("skills.rejected")["payload"]["reason"]
    assert "skills.search" not in watch.types()


def test_the_surface_says_whether_this_machine_can_download_at_all(bus, tmp_path):
    """The panel needs this on every repaint, not once at connect: a window that opens later has
    to say the same sentence about this machine as one that has been open since launch."""
    with_fetcher = service_at(tmp_path, bus, fetcher=StubFetcher(tmp_path))
    paint = with_fetcher.surface()
    assert paint.can_download is True
    assert paint.fetcher == "skills@1.7.4 (stub)"

    without = service_at(tmp_path / "other", bus)
    bare = without.surface()
    assert bare.can_download is False
    assert bare.fetcher == "", "and the panel says there is no search box rather than showing one"


async def test_an_installed_skill_arrives_switched_off_and_says_where_it_came_from(bus, tmp_path):
    """The whole of ADR-093 in one row: text from a stranger, held, not in effect.

    ``SKILL_HEADER`` tells the model that the instructions below are ones the person wrote or
    confirmed. That sentence stays true only because nothing here confirms anything on the person's
    behalf.
    """
    fetcher = StubFetcher(tmp_path)
    fetcher.fetched = fetched_from()
    service = service_at(tmp_path, bus, fetcher=fetcher)
    watch = Watch(bus)

    skill = await service.install("microsoft/azure-skills", "review-diff")
    assert skill is not None
    assert (skill.source, skill.enabled) == ("downloaded", False)
    assert (skill.origin, skill.upstream) == ("microsoft/azure-skills", "review-diff")
    assert (skill.hash, skill.extra_files) == ("a" * 64, 1)

    raw = json.loads(service.store.path_for(skill.id).read_text(encoding="utf-8"))
    assert raw["origin"] == "microsoft/azure-skills", (
        "the provenance lives in the file, so a person reading the directory learns where it came "
        "from and a hand-edit cannot lose it"
    )

    paint = watch.last("skills.state")["payload"]
    assert paint["counts"] == {
        "skills": 1,
        "enabled": 0,
        "from_conversation": 0,
        "downloaded": 1,
        "broken": 0,
    }
    assert (paint["injected"], paint["omitted"]) == (0, 0), "a stranger's words are not in the turn"
    assert fetcher.promoted == [skill.id], (
        "the fetched copy is filed under the id of the record that owns it"
    )


async def test_a_fetch_that_was_refused_leaves_no_row_and_no_file(bus, tmp_path):
    fetcher = StubFetcher(tmp_path)
    fetcher.error = DownloadError("the fetch of nope/repo@x did not finish within 120 s")
    service = service_at(tmp_path, bus, fetcher=fetcher)
    watch = Watch(bus)

    assert await service.install("nope/repo", "x") is None
    assert service.store.skills() == []
    assert not (tmp_path / "skills").exists(), "a refused download costs the person nothing"
    assert "did not finish within 120 s" in watch.last("skills.rejected")["payload"]["reason"]
    assert "skills.state" not in watch.types()


async def test_pressing_install_twice_does_not_clone_the_repository_twice(bus, tmp_path):
    fetcher = StubFetcher(tmp_path)
    fetcher.fetched = fetched_from()
    service = service_at(tmp_path, bus, fetcher=fetcher)
    watch = Watch(bus)

    first, second = await asyncio.gather(
        service.install("a/b", "s"), service.install("a/b", "s")
    )
    assert first is not None and second is None
    assert fetcher.calls == [("a/b", "s")], "one click's worth of cloning"
    assert "already being fetched" in watch.last("skills.rejected")["payload"]["reason"]
    assert await service.install("a/b", "s") is not None, "the flag is cleared, so the button works"


async def test_an_update_that_found_the_same_content_says_nothing_was_changed(bus, tmp_path):
    fetcher = StubFetcher(tmp_path)
    fetcher.fetched = fetched_from()
    service = service_at(tmp_path, bus, fetcher=fetcher)
    skill = await service.install("microsoft/azure-skills", "review-diff")
    assert skill is not None
    service.update(skill.id, enabled=True)
    watch = Watch(bus)

    assert await service.update_source(skill.id) is None
    assert "nothing was changed" in watch.last("skills.rejected")["payload"]["reason"]
    held = service.store.get(skill.id)
    assert held is not None and held.enabled is True, (
        "an update that changed nothing does not switch anything off — the person would have to "
        "re-activate a skill whose text never moved"
    )


async def test_an_update_that_brought_new_words_switches_the_skill_off(bus, tmp_path):
    fetcher = StubFetcher(tmp_path)
    fetcher.fetched = fetched_from()
    service = service_at(tmp_path, bus, fetcher=fetcher)
    skill = await service.install("microsoft/azure-skills", "review-diff")
    assert skill is not None
    service.update(skill.id, enabled=True)
    watch = Watch(bus)

    fetcher.fetched = fetched_from(hash_="b" * 64, prompt="read the diff and the tests")
    updated = await service.update_source(skill.id)
    assert updated is not None
    assert updated.prompt == "read the diff and the tests"
    assert updated.hash == "b" * 64
    assert updated.enabled is False, (
        "the instructions now in the file are not the ones this person last read, so they are not "
        "in the turn until they read them and say so"
    )
    assert (updated.origin, updated.upstream) == ("microsoft/azure-skills", "review-diff"), (
        "an update cannot change where a skill came from, or it could be pointed at a new source"
    )
    paint = watch.last("skills.state")["payload"]
    assert paint["counts"]["enabled"] == 0 and paint["counts"]["downloaded"] == 1


async def test_an_update_refuses_to_overwrite_words_the_person_wrote(bus, tmp_path):
    """The one case an update button must not mean.

    The fetched copy is the record of what was installed; if the person's file no longer matches it,
    somebody changed it, and replacing those words with a stranger's is not what "update" says.
    """
    fetcher = StubFetcher(tmp_path)
    fetcher.fetched = fetched_from()
    service = service_at(tmp_path, bus, fetcher=fetcher)
    skill = await service.install("microsoft/azure-skills", "review-diff")
    assert skill is not None
    assert service.update(skill.id, prompt="my own instruction") is not None
    watch = Watch(bus)

    fetcher.fetched = fetched_from(hash_="b" * 64, prompt="their new words")
    assert await service.update_source(skill.id) is None
    refused = watch.last("skills.rejected")["payload"]["reason"]
    assert "edited by hand" in refused and "install it again" in refused
    held = service.store.get(skill.id)
    assert held is not None and held.prompt == "my own instruction"
    assert fetcher.calls == [("microsoft/azure-skills", "review-diff")], (
        "the refusal comes before the clone: an update that is going to be refused should not "
        "fetch a repository first to find out"
    )


async def test_an_update_of_a_skill_this_person_wrote_is_refused(bus, tmp_path):
    service = service_at(tmp_path, bus, fetcher=StubFetcher(tmp_path))
    mine = service.create(name="mine", prompt="a rule I typed")
    assert mine is not None
    watch = Watch(bus)

    assert await service.update_source(mine.id) is None
    assert "was not fetched from anywhere" in watch.last("skills.rejected")["payload"]["reason"]


async def test_an_update_of_a_skill_whose_fetched_copy_is_gone_says_what_to_do(bus, tmp_path):
    fetcher = StubFetcher(tmp_path)
    fetcher.fetched = fetched_from()
    service = service_at(tmp_path, bus, fetcher=fetcher)
    skill = await service.install("microsoft/azure-skills", "review-diff")
    assert skill is not None
    fetcher.installed.clear()
    watch = Watch(bus)

    assert await service.update_source(skill.id) is None
    refused = watch.last("skills.rejected")["payload"]["reason"]
    assert "no longer in" in refused and "install it again" in refused, (
        "without the installed copy there is no way to tell a hand-edit from an untouched skill, "
        "and guessing either way can throw away the person's own words"
    )


async def test_an_update_of_an_id_that_is_not_there_is_answered_the_same_way_as_a_delete(
    bus, tmp_path
):
    service = service_at(tmp_path, bus, fetcher=StubFetcher(tmp_path))
    watch = Watch(bus)

    assert await service.update_source("skill_0000000000000009") is None
    assert "skill_0000000000000009" in watch.last("skills.rejected")["payload"]["reason"]


async def test_deleting_a_downloaded_skill_removes_the_fetched_copy_too(bus, tmp_path):
    fetcher = StubFetcher(tmp_path)
    fetcher.fetched = fetched_from()
    service = service_at(tmp_path, bus, fetcher=fetcher)
    skill = await service.install("microsoft/azure-skills", "review-diff")
    assert skill is not None

    assert service.delete(skill.id) is True
    assert fetcher.forgotten == [skill.id]
    assert fetcher.installed == {}, (
        "the record and the somebody-else's-files directory are one thing to the person, so one "
        "delete removes both"
    )


async def test_a_promote_that_fails_undoes_the_install_it_started(bus, tmp_path):
    """A half-installed download is worse than a refusal.

    The record is written before the fetched copy is moved into its permanent directory, so an
    ``OSError`` in that move leaves the panel listing a downloaded skill whose directory is missing
    or half written — and its "update from the repository" button would then read a directory that
    is not there. Everything this call made goes back out with the refusal, so the panel ends in a
    state the person can act on rather than in a half-state.
    """
    fetcher = PromoteFails(tmp_path)
    fetcher.fetched = fetched_from()
    service = service_at(tmp_path, bus, fetcher=fetcher)
    watch = Watch(bus)

    assert await service.install("microsoft/azure-skills", "review-diff") is None
    assert service.store.skills() == [], "no row is left claiming a download that has no files"
    assert fetcher.promoted, "the move was attempted, which is what this test is about"
    assert fetcher.forgotten == fetcher.promoted, "the fetched copy is filed away again"
    assert fetcher.installed == {}
    refused = watch.last("skills.rejected")["payload"]["reason"]
    assert "could not be put in place" in refused and "the skill was not added" in refused
    assert "PermissionError" in refused, "the failure is named, not smoothed over"
    assert "skills.state" not in watch.types(), "a failed install repaints nothing"


async def test_an_update_whose_files_do_not_arrive_keeps_the_text_it_had(bus, tmp_path):
    """The row already carries the new words when the move fails, so the row goes back.

    ``apply_upstream`` runs before the fetched copy is put in place: an ``OSError`` there leaves a
    skill quoting text no file on this machine holds. The record is put back to what it held, and
    the residue that survives — the skill switched off — is the safe half of the two.
    """
    fetcher = PromoteFails(tmp_path, after=1)
    fetcher.fetched = fetched_from()
    service = service_at(tmp_path, bus, fetcher=fetcher)
    skill = await service.install("microsoft/azure-skills", "review-diff")
    assert skill is not None
    assert service.update(skill.id, enabled=True) is not None
    watch = Watch(bus)

    fetcher.fetched = fetched_from(hash_="b" * 64, prompt="their new words")
    assert await service.update_source(skill.id) is None

    held = service.store.get(skill.id)
    assert held is not None
    assert held.prompt == "read the diff", "the skill keeps the text its files actually hold"
    assert held.hash == "a" * 64
    assert held.enabled is False, (
        "the person sees the skill stopped rather than one quoting words no file on this machine "
        "holds"
    )
    assert fetcher.forgotten == [skill.id], "the staging copy is discarded, not left to pile up"
    refused = watch.last("skills.rejected")["payload"]["reason"]
    assert "could not be put in place" in refused and "keeps the text it had" in refused
