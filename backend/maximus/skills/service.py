"""The owner of the skills surface: the files, the socket's commands, and the one model call.

Why a service rather than letting ``server/app.py`` call the store directly: three things have to
agree, and only one object can hold all three. The store knows what is on disk, the runtime knows
what it will inject, and the socket knows what the person just asked for. The surface is where
they meet — and the distillation call needs the provider, the conversation and the inference slot,
none of which the store should know about.

Two rules worth naming, because they are the ones a reader would otherwise have to trust:

**A skill is not a capability.** Nothing here touches the tool registry, the permission policy or
the approval cards. An activated skill changes what the model is *told*; it cannot make a tool
call allowed. The injected header says so to the model as well, in the same message.

**A proposal is not a record.** ``skills.proposal`` goes out with ``replay=False`` and nothing is
held on the server. Confirming one is a ``skill.create`` carrying the text the person saw, so the
thing they approved and the thing that gets written are the same bytes.

**A download is not an activation** (ADR-093). The search path and the install path go through a
third-party program that clones somebody else's repository, and nothing in this service treats the
result as in effect: a fetched skill is written **switched off**, with its origin recorded, and an
update that changed its text switches it off again. The person reads the whole text in the row and
activates it by name, which is what keeps the injected block's promise — "a standing instruction
they wrote or confirmed" — literally true for text this machine fetched from a stranger.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from ..config import SkillsConfig
from ..events import (
    SkillProposal,
    SkillsRejected,
    SkillsSearch,
    SkillsSurface,
    new_id,
    now_iso,
)
from ..llm.provider import LLMProvider
from ..llm.types import GenerationParams
from ..server.bus import EventBus
from ..store.conversations import ConversationStore
from .distiller import DistilFailed, distil
from .downloads import MAX_RESULTS, DownloadError, SkillFetcher
from .store import Skill, SkillError, SkillStore

log = logging.getLogger("maximus.skills")


class SkillsService:
    """Skills, as one thing the panel, the runtime and the disk all agree about."""

    def __init__(
        self,
        *,
        store: SkillStore,
        config: SkillsConfig,
        provider: LLMProvider,
        params: GenerationParams,
        conversations: ConversationStore | None,
        slot_busy: Callable[[], bool],
        bus: EventBus | None = None,
        fetcher: SkillFetcher | None = None,
    ) -> None:
        self._store = store
        self._config = config
        self._provider = provider
        self._params = params
        self._conversations = conversations
        # One question about the machine's single inference slot, asked as a callable rather than
        # by holding the runtime: the entry point builds this service *before* the runtime, because
        # the runtime is handed this service's hook when it is constructed. A cycle broken by a
        # lambda, which is the same move ``__main__`` already makes for the dream scheduler's idle
        # probe.
        self._slot_busy = slot_busy
        self._bus = bus
        # One distillation at a time. Not a queue: a second request while one is in flight is a
        # person clicking a button twice, and running two model calls over the same conversation
        # would spend the slot twice to produce two proposals nobody asked for.
        self._distilling = False
        # The program that fetches a skill, or ``None`` in a build that has no skills layer at all.
        # Resolved once, at launch, by the entry point — which is what makes ``[skills].cli_path``
        # restart-required a true sentence rather than a policy someone hoped for.
        self._fetcher = fetcher
        # One download at a time, for the same reason as the distillation above and with a sharper
        # edge: a fetch clones a repository, and two of them at once would be two clones racing into
        # the same scratch directory. Searches are not gated — they write nothing, and each one has
        # its own deadline.
        self._fetching = False

    @property
    def store(self) -> SkillStore:
        return self._store

    @property
    def config(self) -> SkillsConfig:
        return self._config

    # --------------------------------------------------------------------- the surface

    def surface(self) -> SkillsSurface:
        base = self._store.surface(
            enabled=self._config.enabled,
            max_context_chars=self._config.max_context_chars,
        )
        if self._fetcher is None:
            return base
        # The store has no idea that a fetcher exists — it reads files — so the two download fields
        # are added here, where the process's one view of "what can this machine do" lives. They are
        # on every repaint rather than sent once, so a window that connects late says the same
        # sentence about this machine as one that has been open since launch.
        return base.model_copy(
            update={
                "can_download": self._fetcher.available,
                "fetcher": self._fetcher.describe(),
            }
        )

    def _publish(self) -> None:
        if self._bus is None:
            return
        # ``replay=False`` because this is a state frame (``server/bus.py`` STATE_TYPES): a window
        # that reconnects gets it from ``session.hello``, and a buffered older paint arriving after
        # the fresh one would be a lie about what is in effect.
        self._bus.publish("skills.state", self.surface(), replay=False)

    def _reject(self, reason: str, fields: tuple[str, ...] = ()) -> None:
        if self._bus is not None:
            self._bus.publish("skills.rejected", SkillsRejected(reason=reason, fields=fields))
        log.warning("skills: refused — %s", reason)

    # ------------------------------------------------------------------------ commands

    def list_skills(self) -> None:
        """Re-read the directory and paint. This is how a hand-edit shows up without a restart."""
        self._store.reload()
        self._publish()

    def create(
        self,
        *,
        name: str,
        prompt: str,
        summary: str = "",
        source: str = "manual",
        conversation_id: str = "",
    ) -> Skill | None:
        try:
            skill = self._store.create(
                name=name,
                prompt=prompt,
                summary=summary,
                source=source,  # type: ignore[arg-type]
                conversation_id=conversation_id,
            )
        except SkillError as exc:
            self._reject(exc.message, exc.fields)
            return None
        self._publish()
        return skill

    def update(self, skill_id: str, **changes: Any) -> Skill | None:
        try:
            skill = self._store.update(skill_id, **changes)
        except SkillError as exc:
            self._reject(exc.message, exc.fields)
            return None
        if skill is None:
            self._reject(
                f"no skill with id {skill_id!r} — it may have been a file this build could not "
                "read; the panel lists those with the reason",
                ("skill_id",),
            )
            return None
        self._publish()
        return skill

    def delete(self, skill_id: str) -> bool:
        skill = self._store.delete(skill_id)
        if skill is None:
            self._reject(
                f"no skill with id {skill_id!r} — it may have been a file this build could not "
                "read; the panel lists those with the reason",
                ("skill_id",),
            )
            return False
        # A downloaded skill is two things on disk: the record this person owns, and the copy the
        # fetcher wrote out of the repository. Deleting one and leaving the other would be a
        # directory full of somebody else's files that no row in any panel accounts for.
        if self._fetcher is not None and self._fetcher.forget(skill_id):
            log.info("skills: also removed the fetched copy of %s", skill_id)
        self._publish()
        return True

    # ---------------------------------------------------------------------- downloading

    @property
    def fetcher(self) -> SkillFetcher | None:
        return self._fetcher

    def _no_fetcher(self) -> bool:
        """Refuse a download in the words the fetcher's own resolution produced.

        The sentence is the one written at launch, when the app looked for the program and its node
        runtime and found one, the other, or neither. Reusing it here is the point: the panel and
        the startup log cannot then disagree about what this machine has.
        """
        if self._fetcher is not None and self._fetcher.available:
            return False
        reason = (
            self._fetcher.problem
            if self._fetcher is not None
            else "this build has no skill fetcher — the panel can still write skills by hand"
        )
        self._reject(reason)
        return True

    async def search(self, query: str, owner: str = "") -> None:
        """Ask the index for a keyword and publish what it named. Writes nothing, ever."""
        if self._no_fetcher():
            return
        assert self._fetcher is not None
        try:
            results, note = await self._fetcher.search(query, owner)
        except DownloadError as exc:
            self._reject(exc.message, exc.fields)
            return
        except Exception as exc:  # a background task must never die quietly
            log.exception("skills: the search failed")
            self._reject(f"the search failed: {type(exc).__name__}: {exc}")
            return
        if self._bus is not None:
            # Not a surface and not replayed: this is the answer to one window's question. A full
            # page is reported as truncated because the index names at most ``MAX_RESULTS`` skills
            # for any query — "here are 20" is not the same sentence as "there are 20".
            self._bus.publish(
                "skills.search",
                SkillsSearch(
                    query=query,
                    results=results,
                    note=note,
                    at=now_iso(),
                    truncated=len(results) >= MAX_RESULTS,
                    owner=owner,
                ),
                replay=False,
            )

    async def install(self, source: str, skill: str) -> Skill | None:
        """Fetch one skill from one repository and hold it as a switched-off skill.

        The order matters. The fetch happens **before** the record is written, so a repository that
        does not exist, a skill name that is not in it, or a body too long for this build to hold
        costs nothing: no row appears, no file is written, and the refusal is the only thing the
        person sees. The record is written before the fetched copy is moved into its permanent
        directory, so the id in the file name and the id the copy is filed under are the same id by
        construction.
        """
        if self._no_fetcher():
            return None
        assert self._fetcher is not None
        if self._fetching:
            self._reject("a skill is already being fetched — wait for it to finish")
            return None
        self._fetching = True
        staging = self._fetcher.staging_for(".pending")
        try:
            try:
                fetched = await self._fetcher.fetch(source, skill, staging)
            except DownloadError as exc:
                self._fetcher.discard(staging)
                self._reject(exc.message, exc.fields)
                return None
            except Exception as exc:
                self._fetcher.discard(staging)
                log.exception("skills: the fetch failed")
                self._reject(f"fetching the skill failed: {type(exc).__name__}: {exc}")
                return None
            try:
                created = self._store.create(
                    name=fetched.name,
                    prompt=fetched.prompt,
                    summary=fetched.summary,
                    source="downloaded",
                    enabled=False,
                    origin=source,
                    upstream=fetched.upstream,
                    hash=fetched.hash,
                    extra_files=fetched.extra_files,
                )
            except SkillError as exc:
                self._fetcher.discard(staging)
                self._reject(exc.message, exc.fields)
                return None
            try:
                self._fetcher.promote(staging, created.id)
            except OSError as exc:
                # The row is in the store and the copy that goes with it is not, which is a panel
                # listing a downloaded skill whose directory is missing or half written — and its
                # "update from the repository" button would then be reading a directory that is not
                # there. Everything this call made goes back out with the refusal, so the panel ends
                # in the state the person can act on rather than in a half-state.
                log.exception(
                    "skills: the fetched copy of %s could not be put in place", created.id
                )
                self._fetcher.discard(staging)
                self._fetcher.forget(created.id)
                self._store.delete(created.id)
                self._reject(
                    "the downloaded files could not be put in place"
                    f" ({type(exc).__name__}: {exc}) — the skill was not added"
                )
                return None
        finally:
            self._fetching = False
        if fetched.note:
            log.info("skills: %s — %s", created.id, fetched.note)
        self._publish()
        return created

    async def update_source(self, skill_id: str) -> Skill | None:
        """Re-fetch a downloaded skill from the repository already recorded for it.

        Three outcomes, and each says which it was:

        **Nothing to update.** The content hash the fetcher reports matches the one this machine
        installed, so nothing is written and the panel is told the skill is already current.

        **Refused because the text is not what was fetched.** The person edited the skill's own file
        (or the fetched copy), so an update would silently replace words they wrote with words a
        stranger wrote. That is not what an update button means, so it is refused, with the remedy
        in the same sentence.

        **Updated, and switched off.** The text changed, so the instructions in effect are no longer
        the ones this person last read: the skill stops being in effect, and activating it again is
        the confirmation. Same rule as the install, same reason.
        """
        if self._no_fetcher():
            return None
        assert self._fetcher is not None
        current = self._store.get(skill_id)
        if current is None:
            self._reject(
                f"no skill with id {skill_id!r} — it may have been a file this build could not "
                "read; the panel lists those with the reason",
                ("skill_id",),
            )
            return None
        if current.source != "downloaded" or not (current.origin and current.upstream):
            self._reject(
                f"{current.name!r} was not fetched from anywhere, so there is nothing to update it "
                "from — its text is yours to edit",
                ("skill_id",),
            )
            return None
        if self._fetching:
            self._reject("a skill is already being fetched — wait for it to finish")
            return None

        installed = self._fetcher.read_fetched(self._fetcher.staging_for(skill_id))
        if not installed:
            self._reject(
                f"the copy this app fetched of {current.origin}@{current.upstream} is no longer in "
                f"{self._fetcher.staging_for(skill_id)}, so there is nothing to compare an update "
                "against — delete the skill and install it again"
            )
            return None
        if installed != current.prompt:
            self._reject(
                f"the text in {self._store.path_for(skill_id)} is not the text this app fetched "
                f"from {current.origin}@{current.upstream} — it was edited by hand, and updating "
                "would replace what you wrote with what they published. Delete the skill and "
                "install it again to take the published version."
            )
            return None

        self._fetching = True
        staging = self._fetcher.staging_for(".pending")
        try:
            try:
                fetched = await self._fetcher.fetch(current.origin, current.upstream, staging)
            except DownloadError as exc:
                self._fetcher.discard(staging)
                self._reject(exc.message, exc.fields)
                return None
            except Exception as exc:
                self._fetcher.discard(staging)
                log.exception("skills: the update fetch failed")
                self._reject(f"fetching the update failed: {type(exc).__name__}: {exc}")
                return None
            if self._fetcher.same_hash(fetched.hash, current.hash):
                self._fetcher.discard(staging)
                self._reject(
                    f"{current.origin}@{current.upstream} is the same content this machine already "
                    f"installed ({current.hash[:12] or 'no hash recorded'}) — nothing was changed"
                )
                return None
            try:
                updated = self._store.apply_upstream(
                    skill_id,
                    name=fetched.name,
                    prompt=fetched.prompt,
                    summary=fetched.summary,
                    hash=fetched.hash,
                    extra_files=fetched.extra_files,
                )
            except SkillError as exc:
                self._fetcher.discard(staging)
                self._reject(exc.message, exc.fields)
                return None
            if updated is None:  # the row went away under us — a second window deleted it
                self._fetcher.discard(staging)
                self._reject(f"the skill {skill_id!r} is gone — nothing was updated")
                return None
            try:
                self._fetcher.promote(staging, skill_id)
            except OSError as exc:
                # The row already carries the new text and the files behind it did not arrive, so
                # the row is put back to what it held. ``apply_upstream`` also switches the skill
                # off, and that residue is the safe one: the person sees the skill stopped, with the
                # words they had before, rather than a skill quoting text no file on this machine
                # holds.
                log.exception(
                    "skills: the updated copy of %s could not be put in place", skill_id
                )
                self._fetcher.discard(staging)
                self._fetcher.forget(skill_id)
                self._store.apply_upstream(
                    skill_id,
                    name=current.name,
                    prompt=current.prompt,
                    summary=current.summary,
                    hash=current.hash,
                    extra_files=current.extra_files,
                )
                self._reject(
                    "the updated files could not be put in place"
                    f" ({type(exc).__name__}: {exc}) — the skill keeps the text it had"
                )
                return None
        finally:
            self._fetching = False
        if fetched.note:
            log.info("skills: %s — %s", skill_id, fetched.note)
        self._publish()
        return updated

    # ------------------------------------------------------------------- distillation

    async def distil(self, steer: str = "") -> SkillProposal | None:
        """Read this conversation and propose a skill. Publishes the proposal, or the refusal.

        Refused rather than queued when the inference slot is busy: a distillation is a model call
        like any other, and the person who typed the message that holds the slot did not ask for a
        second call to be waiting behind it. The panel says so, and the button can be pressed again
        once the answer is done.
        """
        if self._distilling:
            self._reject("a skill is already being read out of this conversation — wait for it")
            return None
        if self._conversations is None:
            self._reject("there is no conversation store in this build, so nothing to read")
            return None
        if self._slot_busy():
            self._reject(
                "the assistant is answering right now — the skill can be read out of this "
                "conversation once that answer is done"
            )
            return None
        messages = [
            message
            for message in self._conversations.transcript(self._config.distill_max_messages)
            if message.state != "failed"
        ]
        conversation_id = self._conversations.active_conversation_id()
        self._distilling = True
        try:
            distilled = await distil(
                provider=self._provider,
                params=self._params,
                config=self._config,
                messages=messages,
                steer=steer,
            )
        except DistilFailed as exc:
            self._reject(exc.message)
            if exc.detail:
                log.warning("skills: the model answered — %.400s", exc.detail)
            return None
        except Exception as exc:  # never let a background task die quietly
            log.exception("skills: distillation failed")
            self._reject(f"reading the conversation failed: {type(exc).__name__}: {exc}")
            return None
        finally:
            self._distilling = False
        proposal = SkillProposal(
            proposal_id=new_id("proposal"),
            name=distilled.name,
            summary=distilled.summary,
            prompt=distilled.prompt,
            conversation_id=conversation_id,
            model=distilled.model,
            created_at=now_iso(),
            note=distilled.note,
        )
        if self._bus is not None:
            # Not replayed, and not part of the surface: it is a question, not a record. A window
            # that connects later has not shown anyone this conversation, so it cannot be asked to
            # confirm a skill out of it.
            self._bus.publish("skills.proposal", proposal, replay=False)
        log.info(
            "skills: proposed %r from %s (%d chars, %s)",
            proposal.name,
            conversation_id,
            len(proposal.prompt),
            proposal.note,
        )
        return proposal

    # ------------------------------------------------------------- the runtime's hook

    def context_hook(self) -> Callable[[], str]:
        """The callable the runtime asks for on every turn.

        A hook rather than the runtime learning that a skills directory exists — the same shape as
        ``context_provider`` for memory recall. It reads the *live* config each call, which is what
        makes ``[skills].max_context_chars`` a live setting.
        """

        def recall() -> str:
            block = self._store.context_block(self._config.max_context_chars)
            if block.omitted:
                log.info(
                    "skills: %d activated skill(s) did not fit in %d characters and were left out "
                    "of this turn",
                    block.omitted,
                    self._config.max_context_chars,
                )
            return block.text

        return recall

    def apply_config(self, config: SkillsConfig) -> None:
        """Take a live settings patch, then repaint.

        The repaint is the point: ``max_context_chars`` decides how many activated skills fit, so
        a patch to it changes ``injected``/``omitted`` on the surface, and a panel that kept the
        old numbers would report a budget the process is not using.

        The fetcher is handed the same object because two of these keys are its deadlines, read when
        a search or a fetch starts. What it does *not* take from the patch is which program runs or
        where the files live — those were decided at launch, and ``settings.py`` refuses them.
        """
        self._config = config
        if self._fetcher is not None:
            self._fetcher.apply_config(config)
        self._publish()


__all__ = ["SkillsService"]
