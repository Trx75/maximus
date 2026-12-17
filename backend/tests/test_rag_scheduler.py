"""The night clock: when the index walks again, and what one fire leaves behind (ADR-165).

The clock's bones are ``dream/scheduler.py``'s, so its tests ask the dream's questions — does a
busy machine *wait* rather than skip, does a night the machine slept through get made up **once**,
does a moved hour land **without a restart** — and adds the ones only this fire has: a fire walks
*every* declared root in one ledger row, a refused root buys its row with the sentence, a press
at 01:59 holds the one walk slot and the clock defers rather than spending the occurrence on a
refusal, and the severed fire — a backend stop mid-walk — writes **no** row, because the row is
what a fire *ends* with.

The service is the real one, with its two outside seams faked the way ``test_rag_service.py``
fakes them (a canned ``availability`` dial, a recording ``index_root``), because the clock's whole
contract is that a fire is *the panel's own press, awaited* — same sentences, same single-flight,
same frames. One test swaps the recording walk for the real one to fingerprint the corpus law at
fire depth: nothing under the walked tree moves, ever, whatever the schedule says.

The clock pair is injected (ADR-136): every question this class answers has a date in it.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from maximus.config import DocumentsConfig, RagConfig
from maximus.rag import index as index_module
from maximus.rag import service as service_module
from maximus.rag.extract import extract_text
from maximus.rag.index import IndexReport
from maximus.rag.qdrant import RagAvailability
from maximus.rag.scheduler import DocumentsScheduler
from maximus.rag.service import DocumentsService
from maximus.server.bus import EventBus
from maximus.store.db import connect, migrate
from maximus.store.documents import DocumentsStore

MORNING = datetime(2026, 10, 13, 9, 0, 0)


# --------------------------------------------------------------------------- the harness


@pytest.fixture(autouse=True)
def _in_process_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 161 precedent, visible in one place: the *sequence* and the law are under test here,
    not the process wall, and the wall would cost this file ~4 spawns per second of wall time.
    """
    monkeypatch.setattr(index_module, "extract_text_guarded", extract_text)


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[DocumentsStore]:
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    yield DocumentsStore(conn)
    conn.close()


@pytest.fixture()
def corpus(tmp_path: Path) -> Path:
    root = tmp_path / "corpus"
    (root / "notes").mkdir(parents=True)
    (root / "note.txt").write_text("Un texte, jamais bouge.", encoding="utf-8")
    (root / "notes" / "deux.md").write_text("Deuxieme fichier, stable.", encoding="utf-8")
    (root / "video.mp4").write_bytes(b"\x00\x01" * 50)
    return root


class FakeClock:
    """The dream's clock: a naive *local* wall the test can turn — the schedule is read local."""

    def __init__(self, start: datetime) -> None:
        self._at = start

    def now(self) -> datetime:
        return self._at

    def advance(self, seconds: float) -> None:
        self._at += timedelta(seconds=seconds)


def utc(wall: datetime) -> datetime:
    """The same conversion the scheduler defaults to — both sides of every comparison together."""
    return wall.astimezone(UTC)


class FakeClient:
    """Context-managed like the walk's; records deletes, tolerates the walk's other calls."""

    def __init__(self) -> None:
        self.deleted: list[tuple[str, str, str]] = []

    def __enter__(self) -> FakeClient:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def delete_points_by_payload(self, name: str, key: str, value: str) -> None:
        self.deleted.append((name, key, value))


def ok_receipt(_rag: RagConfig) -> RagAvailability:
    return RagAvailability(True, "collection maximus_documents has 0 points", points=0)


def make_service(
    store: DocumentsStore,
    bus: EventBus,
    *,
    rag: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
    walk: dict[str, IndexReport] | None = None,
    calls: list[str] | None = None,
) -> DocumentsService:
    """The real service with its two outside seams canned (the 162 way)."""
    monkeypatch.setattr(service_module, "availability", ok_receipt)
    monkeypatch.setattr(service_module, "package_present", lambda: True)

    def index_root_stub(**kwargs: Any) -> IndexReport:
        root = str(kwargs["root"])
        if calls is not None:
            calls.append(root)
        if walk is not None and root in walk:
            return walk[root]
        return IndexReport(root=root, seen=1, indexed=1, chunks=2)

    monkeypatch.setattr(service_module, "index_root", index_root_stub)
    return DocumentsService(
        rag_source=lambda: RagConfig(enabled=rag["enabled"]),
        store=store,
        data_dir=Path("C:/unused-in-these-tests"),
        bus=bus,
        client_factory=lambda _rag: FakeClient(),  # type: ignore[arg-type,return-value]
        embedder_factory=lambda **_kw: None,  # type: ignore[arg-type]
    )


def scheduler_for(
    store: DocumentsStore,
    service: DocumentsService,
    *,
    clock: FakeClock,
    rag: dict[str, bool],
    busy: dict[str, bool] | None = None,
    **config: Any,
) -> DocumentsScheduler:
    config.setdefault("enabled", True)
    config.setdefault("schedule", "02:00")
    sched = DocumentsScheduler(
        service=service,
        store=store,
        config=DocumentsConfig(**config),
        rag_source=lambda: RagConfig(enabled=rag["enabled"]),
        idle_probe=lambda: not (busy or {}).get("busy", False),
        now=clock.now,
        to_utc=utc,
        poll_s=0.01,
    )
    # The composition root installs this hook; a scheduler without it paints its fields as
    # defaults, and half these tests would be asserting the absence of wiring, not behaviour.
    service.set_state_augment(sched.augment)
    return sched


async def wait_for(predicate: Any, why: str, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(why)
        await asyncio.sleep(0.01)


# ------------------------------------------------------------------ arming at launch


async def test_a_disabled_clock_starts_nothing_however_due(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rag = {"enabled": True}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    clock = FakeClock(MORNING)  # 02:00 long past — the schedule would be *due* if it existed
    sched = scheduler_for(store, service, clock=clock, rag=rag, enabled=False, catch_up=True)
    with caplog.at_level("INFO", logger="maximus.rag"):
        await sched.start()
        await asyncio.sleep(0.1)
    assert "off ([documents].enabled = false)" in caplog.text
    assert sched._loop_task is None
    assert store.last_run() is None, "due is not permission; the switch is"


async def test_a_clock_finds_retrieval_off_and_arms_nothing(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The switch the walk itself refuses on, named at startup instead of nightly in the log."""
    rag = {"enabled": False}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    sched = scheduler_for(store, service, clock=FakeClock(MORNING), rag=rag, catch_up=False)
    with caplog.at_level("INFO", logger="maximus.rag"):
        await sched.start()
        await asyncio.sleep(0.05)
    assert "retrieval is switched off ([rag].enabled = false)" in caplog.text
    assert sched._loop_task is None
    assert store.last_run() is None


async def test_no_schedule_walks_the_panel_only_then_arms_when_an_hour_arrives(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Empty is a posture, not a broken value — and filling it in must not cost a restart."""
    rag = {"enabled": True}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    sched = scheduler_for(
        store, service, clock=FakeClock(MORNING), rag=rag, schedule="", catch_up=False
    )
    with caplog.at_level("INFO", logger="maximus.rag"):
        await sched.start()
    assert "no schedule" in caplog.text and "panel walks only" in caplog.text
    assert sched._loop_task is None
    sched.apply_config(sched._config.model_copy(update={"schedule": "03:45"}))
    assert sched._loop_task is not None, "the hour typed in the panel arms the clock itself"
    await sched.stop()


async def test_a_patch_re_arms_a_moved_hour_without_a_restart(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dream's corrected lesson, restated for the corpus: the abandoned hour must not fire, and
    the new one wakes the same sleep — a walk is minutes of CPU, and firing at an hour the person
    just walked away from spends their night on a schedule that no longer exists."""
    rag = {"enabled": True}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    clock = FakeClock(datetime(2026, 10, 13, 3, 0, 0))
    sched = scheduler_for(
        store, service, clock=clock, rag=rag, schedule="03:30", catch_up=False
    )
    await sched.start()
    await asyncio.sleep(0.05)  # the loop is now asleep toward 03:30
    sched.apply_config(sched._config.model_copy(update={"schedule": "04:00"}))
    painted = utc(datetime(2026, 10, 13, 4, 0, 0)).isoformat(timespec="seconds")
    assert service.surface().next_run_at == painted, "the panel answers with the new hour at once"

    clock.advance(31 * 60)  # 03:31: the abandoned hour has passed
    await asyncio.sleep(0.1)
    assert store.last_run() is None, "the hour the person left must not fire"
    clock.advance(31 * 60)  # 04:02: the hour they asked for instead
    await wait_for(lambda: store.last_run() is not None, "the new hour never fired")
    await sched.stop()
    assert store.last_run() is not None


# ------------------------------------------------------------------ one fire, its roots


async def test_a_fire_walks_every_declared_root_in_order_and_writes_one_row(
    store: DocumentsStore, corpus: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fire is the night's *whole* job: the declared corpus, in the order it was declared,
    summed into one receipt — half a corpus indexed nightly is a corpus that quietly drifts."""
    other = tmp_path / "other"
    other.mkdir()
    store.add_source(str(corpus))
    store.add_source(str(other))
    calls: list[str] = []
    walks = {
        str(corpus): IndexReport(root=str(corpus), seen=2, unchanged=1, indexed=1, chunks=3),
        str(other): IndexReport(root=str(other), seen=1, indexed=1, chunks=2),
    }
    rag = {"enabled": True}
    service = make_service(
        store, EventBus(), rag=rag, monkeypatch=monkeypatch, walk=walks, calls=calls
    )
    clock = FakeClock(datetime(2026, 10, 13, 1, 59, 30))
    sched = scheduler_for(store, service, clock=clock, rag=rag)
    await sched.start()
    clock.advance(60)  # 02:00:30
    await wait_for(lambda: store.last_run() is not None, "the 02:00 fire never wrote a row")
    await sched.stop()

    assert calls == [str(corpus), str(other)], "declaration order, every root, one fire"
    row = store.last_run()
    assert row is not None
    assert (row.roots_walked, row.roots_refused) == (2, 0)
    assert (row.seen, row.unchanged, row.indexed, row.chunks) == (3, 1, 2, 5)
    assert row.stopped is False and row.fatal == "" and row.note == ""
    # the panel reads the ledger, not the call
    assert service.surface().last_run_at == row.started_at


async def test_a_refused_root_still_buys_its_row_naming_the_sentence(
    store: DocumentsStore, corpus: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fire was *spent* even when every root refused — and the row carries the words, because
    "the fire refused" without the sentence is the silence every refusal doctrine here refuses.

    This is also what stops catch-up retrying nightly: a fire that started and refused everything
    still counts as that night's run (the incremental rule makes the next night cheap).
    """
    dead = "nothing is listening on 127.0.0.1:6333 — is the container running?"
    rag = {"enabled": True}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    # Overwritten on purpose: the walk's dial answers with the container-down sentence, and the
    # service prints it unchanged — the row must carry the words the panel would have shown.
    monkeypatch.setattr(
        service_module, "availability", lambda _rag: RagAvailability(False, dead)
    )
    store.add_source(str(corpus))
    sched = scheduler_for(
        store, service, clock=FakeClock(MORNING), rag=rag, catch_up=False
    )
    await sched._fire(note="")
    row = store.last_run()
    assert row is not None
    assert (row.roots_walked, row.roots_refused) == (0, 1)
    assert row.seen == 0 and row.chunks == 0
    assert str(corpus) in row.note and dead in row.note


async def test_a_fire_with_nothing_declared_says_so_in_the_row(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk of nothing is still a record: the clock fires into the panel's own sentence —
    and the catch-up rule reads the night as spent, not as owed again at the next launch."""
    rag = {"enabled": True}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    sched = scheduler_for(
        store, service, clock=FakeClock(MORNING), rag=rag, catch_up=False
    )
    await sched._fire(note="night")
    row = store.last_run()
    assert row is not None
    assert (row.roots_walked, row.roots_refused) == (0, 0)
    assert "no folder is declared in the Documents panel — nothing to walk" in row.note
    assert row.note.startswith("night | "), "the catch-up sentence and the walking sentence coexist"


# ------------------------------------------------------------------ the busy gates


async def test_the_hour_arrives_while_the_assistant_is_busy_and_the_clock_waits(
    store: DocumentsStore, corpus: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wait, don't skip — dream's rule at corpus weight: an embed run saturates the cores the
    local inference server shares with the conversation the person is in (2.3-2.5 chunks/s)."""
    rag = {"enabled": True}
    busy = {"busy": True}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    # a real declared root: the retry's row must have something to walk
    store.add_source(str(corpus))
    clock = FakeClock(datetime(2026, 10, 13, 1, 59, 0))
    sched = scheduler_for(store, service, clock=clock, rag=rag, busy=busy)
    await sched.start()

    clock.advance(70)  # 02:01, and the assistant is still in use
    await asyncio.sleep(0.1)
    assert store.last_run() is None, "the hour arrived while the machine was busy"
    retry = utc(clock.now() + timedelta(seconds=120)).isoformat(timespec="seconds")
    assert service.surface().next_run_at == retry, "the occurrence is postponed, never lost"

    busy["busy"] = False
    clock.advance(121)
    await wait_for(lambda: store.last_run() is not None, "the retry never ran once free")
    await sched.stop()
    done = store.last_run()
    assert done is not None and done.note == "", "the deferred fire ran once free, and owed no note"


async def test_a_walk_started_by_a_press_holds_the_slot_and_the_clock_defers(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The one walk slot, guarded before firing: a press at 01:59 means the 02:00 occurrence must
    wait for the press, not spend itself on the single-flight refusal that would follow."""
    rag = {"enabled": True}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    service._running_root = "D:/someone pressed at 01:59"  # the panel's own walk, holding the slot
    clock = FakeClock(datetime(2026, 10, 13, 1, 59, 0))
    sched = scheduler_for(store, service, clock=clock, rag=rag)
    with caplog.at_level("INFO", logger="maximus.rag"):
        await sched.start()
        clock.advance(70)
        await asyncio.sleep(0.1)
    assert "a walk is already running — trying again" in caplog.text
    assert store.last_run() is None
    retry = utc(clock.now() + timedelta(seconds=120)).isoformat(timespec="seconds")
    assert service.surface().next_run_at == retry

    service._running_root = None  # the press finished
    clock.advance(121)
    await wait_for(lambda: store.last_run() is not None, "the deferred fire never ran")
    await sched.stop()


# ------------------------------------------------------------------ catch-up


async def test_a_missed_night_is_made_up_once_and_the_launch_describes_it(
    store: DocumentsStore, corpus: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine was off at 02:00 — far more often than it was on. The launch that morning owes
    that walk, once; the next scheduled fire is described as what it is, not as a second catch-up.
    """
    rag = {"enabled": True}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    store.add_source(str(corpus))
    clock = FakeClock(MORNING)  # 09:00, three hours past the 02:00 nobody walked
    sched = scheduler_for(store, service, clock=clock, rag=rag)
    await sched.start()
    await wait_for(lambda: store.last_run() is not None, "the catch-up never fired at startup")
    first = store.last_run()
    assert first is not None
    assert first.note == (
        "catch-up for the 02:00 fire of 2026-10-13, which this machine did not run"
    )

    # The clock runs on to the next occurrence in the same launch; the note is spent, so the
    # second row says only what it is — the same discipline dream's journal pins.
    clock.advance(17 * 3600 + 61)  # 02:01 on the 14th
    await wait_for(
        lambda: (store.last_run() or first).started_at != first.started_at,
        "the next scheduled fire never ran",
    )
    second = store.last_run()
    assert second is not None
    assert second.note == "", "the same launch does not owe the night twice"
    await sched.stop()


async def test_a_schedule_patch_while_a_catch_up_waits_spends_it_on_the_walk_it_owes(
    store: DocumentsStore, corpus: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(B4, 2026-11-12 audit) The corpus clock's half of the shared hole.

    The 09:00 launch owes the 02:00 walk it slept through; that walk waits behind the busy
    gate, parked a retry ahead in ``_due``. A panel schedule patch lands mid-wait and re-arms
    to 03:45. The old re-arm rewrote ``_due`` to the new hour - the owed walk died silently -
    while ``_catch_up_for`` survived to label the NEXT ordinary fire as the catch-up it never
    was. The owed ``_due`` stands through the re-arm: the catch-up row lands inside one retry,
    and the 03:45 fire says only what it is.
    """
    rag = {"enabled": True}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    store.add_source(str(corpus))
    busy = {"busy": True}
    clock = FakeClock(MORNING)
    sched = scheduler_for(store, service, clock=clock, rag=rag, busy=busy)
    await sched.start()
    await asyncio.sleep(0.05)  # the catch-up walk has hit the busy gate and parked its retry
    sched.apply_config(sched._config.model_copy(update={"schedule": "03:45"}))
    busy["busy"] = False
    clock.advance(121)  # the retry interval has passed on the fake wall
    await wait_for(
        lambda: store.last_run() is not None, "the owed catch-up walk died under the patch"
    )
    first = store.last_run()
    assert first is not None
    assert first.note == (
        "catch-up for the 02:00 fire of 2026-10-13, which this machine did not run"
    )

    clock.advance(int(timedelta(hours=18, minutes=43).total_seconds()))  # 2026-10-14 03:45:01
    await wait_for(
        lambda: (store.last_run() or first).started_at != first.started_at,
        "the new hour never fired",
    )
    second = store.last_run()
    assert second is not None
    assert second.note == "", "the 03:45 fire is scheduled; it has nothing to explain"
    await sched.stop()


async def test_the_catch_up_stands_down_when_the_clock_is_about_to_fire(
    store: DocumentsStore, corpus: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fourteen minutes from the scheduled hour, a catch-up walk and the scheduled walk are the
    same walk paid for twice — the grace check runs *before* the store read, and says what it
    compared rather than claiming the night was spent."""
    rag = {"enabled": True}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    store.add_source(str(corpus))
    clock = FakeClock(datetime(2026, 10, 13, 1, 46, 0))  # 840 s before the hour
    sched = scheduler_for(store, service, clock=clock, rag=rag)
    with caplog.at_level("INFO", logger="maximus.rag"):
        await sched.start()
        await asyncio.sleep(0.05)
    assert "no catch-up at startup — the next 02:00 fire is 840s away" in caplog.text
    assert store.last_run() is None
    clock.advance(901)  # 02:01: the clock takes the hour rather than the launch walking it now
    await wait_for(lambda: store.last_run() is not None, "the scheduled fire never ran")
    row = store.last_run()
    assert row is not None and row.note == "", "on time is on time, nothing to explain"
    await sched.stop()


async def test_a_night_the_ledger_already_holds_is_not_owed_again(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The ledger is the catch-up's only memory: a fire that ran at 02:30 — refused or not — paid
    for the night, and a launch must not walk the corpus a second time because it forgot."""
    rag = {"enabled": True}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    ran_at = utc(datetime(2026, 10, 13, 2, 30, 0)).isoformat(timespec="seconds")
    store.record_run(
        started_at=ran_at,
        finished_at=ran_at,
        roots_walked=0,
        roots_refused=1,
        seen=0,
        unchanged=0,
        indexed=0,
        chunks=0,
        skipped=0,
        retired=0,
        failures=0,
        stopped=False,
    )
    sched = scheduler_for(store, service, clock=FakeClock(MORNING), rag=rag)
    with caplog.at_level("INFO", logger="maximus.rag"):
        await sched.start()
        await asyncio.sleep(0.05)
    # ``ran_at`` travels in the sentence — the line names the row it counted, and both sides of
    # the comparison are read through the same to_utc, so the test pins the pair, not one zone.
    assert "already happened" in caplog.text and ran_at in caplog.text
    last = store.last_run()
    assert last is not None and last.started_at == ran_at, "no new row"
    await sched.stop()


async def test_catch_up_off_leaves_the_night_missed(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rag = {"enabled": True}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    sched = scheduler_for(store, service, clock=FakeClock(MORNING), rag=rag, catch_up=False)
    with caplog.at_level("INFO", logger="maximus.rag"):
        await sched.start()
        await asyncio.sleep(0.05)
    assert "catch-up off ([documents].catch_up = false)" in caplog.text
    assert store.last_run() is None, "a missed night stays missed — the switch's own sentence"
    await sched.stop()


# ------------------------------------------------------------------ stop severs; the walk runs on


async def test_stop_ends_the_clock_but_never_the_walk_already_under_way(
    store: DocumentsStore, corpus: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision (5)'s test. A fire is the service's own walk — a worker thread and a parse with a
    120 s wall no coroutine cancel reaches — so cancelling the clock releases its *await*, and
    the walk keeps going; the severed fire writes **no** row (the row is what ends a fire), the
    night is covered by the next launch's catch-up, and the clock stops asking. Pressing Stop in
    the panel is the way to end a walk; this ends only the clock."""
    started = threading.Event()
    release = threading.Event()

    def blocking_walk(**kwargs: Any) -> IndexReport:
        report = IndexReport(root=str(kwargs["root"]))
        started.set()
        deadline = time.monotonic() + 10.0
        while not release.is_set() and not kwargs["stop_requested"]():
            if time.monotonic() > deadline:
                raise AssertionError("the walk never released")
            time.sleep(0.01)
        report.seen = 1
        return report

    rag = {"enabled": True}
    service = make_service(store, EventBus(), rag=rag, monkeypatch=monkeypatch)
    monkeypatch.setattr(service_module, "index_root", blocking_walk)
    store.add_source(str(corpus))
    clock = FakeClock(datetime(2026, 10, 13, 1, 59, 59))
    sched = scheduler_for(store, service, clock=clock, rag=rag, catch_up=False)
    await sched.start()
    clock.advance(2)  # 02:00:01 — the fire begins, and its walk blocks
    await wait_for(started.is_set, "the fire never reached its walk")
    assert service.walk_running is True

    await sched.stop()
    assert service.walk_running is True, "stop cancelled the clock's await, not the walk itself"
    assert store.last_run() is None, "a severed fire writes no ledger row"

    release.set()
    await asyncio.sleep(0.1)
    assert store.last_run() is None, "a completed-but-severed fire still owes its row to nobody"
    clock.advance(24 * 3600)  # the next 02:00 would come — the clock is gone
    await asyncio.sleep(0.1)
    assert store.last_run() is None, "stop ends the asking"


# ------------------------------------------------------------------ the paint rides the service


async def test_the_clock_paints_its_six_fields_through_the_service(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook inside ``surface()`` is the whole design claim: the service stays the one painter
    of ``documents.state`` — hello, frames, everything — and the clock's fields ride along.
    ``next_run_at`` is ``None`` while nothing is planned, and the panel must not paint that as a
    time."""
    rag = {"enabled": True}
    bus = EventBus()
    service = make_service(store, bus, rag=rag, monkeypatch=monkeypatch)
    clock = FakeClock(datetime(2026, 10, 13, 1, 0, 0))
    sched = scheduler_for(store, service, clock=clock, rag=rag, catch_up=False)
    service.set_state_augment(sched.augment)

    paint = service.surface()
    assert paint.schedule == "02:00"
    assert (paint.schedule_enabled, paint.idle_only, paint.catch_up) == (True, True, False)
    assert paint.next_run_at is None, "unarmed is not a time"
    assert paint.last_run_at is None, "an empty ledger is not last night's failure"

    await sched.start()
    await asyncio.sleep(0.05)
    due = utc(datetime(2026, 10, 13, 2, 0, 0)).isoformat(timespec="seconds")
    assert service.surface().next_run_at == due

    ran_at = utc(datetime(2026, 10, 12, 2, 0, 0)).isoformat(timespec="seconds")
    store.record_run(
        started_at=ran_at,
        finished_at=ran_at,
        roots_walked=1,
        roots_refused=0,
        seen=1,
        unchanged=0,
        indexed=1,
        chunks=1,
        skipped=0,
        retired=0,
        failures=0,
        stopped=False,
    )
    assert service.surface().last_run_at == ran_at, "last night is read off the ledger"

    sub = bus.subscribe(replay_from=0)
    service.publish_state()
    frame = sub.queue.get_nowait()
    assert frame.payload["next_run_at"] == due and frame.payload["schedule"] == "02:00"
    await sched.stop()


# ------------------------------------------------------------------ the law, at fire depth


def fingerprint(root: Path) -> dict[str, tuple[int, int, str]]:
    """The 161 gate's shape: size, mtime_ns, digest — every file under the walked tree."""
    out: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            out[str(path)] = (
                stat.st_size,
                stat.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    return out


class WalkClient:
    """The 161 sequence fakes, re-quoted here (the scheduler file's own copy, same as
    ``test_rag_index`` keeps its own): the walk needs exists/create/upsert/delete to run at all,
    and every point it writes lands in ``upserted`` where the test can read it."""

    def __init__(self) -> None:
        self.created: tuple[str, str] | None = None
        self.deleted: list[tuple[str, str]] = []
        self.upserted: list[dict[str, Any]] = []

    def __enter__(self) -> WalkClient:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def collection_exists(self, name: str) -> bool:
        return True

    def create_collection(self, name: str, embed_model: str) -> None:
        self.created = (name, embed_model)

    def delete_points_by_payload(self, name: str, key: str, value: str) -> None:
        self.deleted.append((key, value))

    def upsert_points(self, name: str, points: list[dict[str, Any]]) -> str:
        self.upserted.extend(points)
        return "acknowledged"


class WalkEmbedder:
    def __init__(self) -> None:
        self.load_calls = 0
        self.batch_sizes: list[int] = []

    def load(self) -> None:
        self.load_calls += 1

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.batch_sizes.append(len(texts))
        return [[0.5] * 768 for _ in texts]


async def test_a_fire_never_writes_to_the_tree_it_walks(
    store: DocumentsStore, corpus: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The series' law at the depth this row adds: the schedule is what runs unattended, so the
    read-only rule gets re-asserted with the *clock* driving a **real** walk — real extractors,
    real incremental rule — against the fixture tree, with only the two outside endpoints faked.

    The collection is the throwaway; the tree never is, whatever hour the panel names.
    """
    monkeypatch.setattr(service_module, "availability", ok_receipt)
    monkeypatch.setattr(service_module, "package_present", lambda: True)
    rag = {"enabled": True}
    client = WalkClient()
    embedder = WalkEmbedder()
    service = DocumentsService(
        rag_source=lambda: RagConfig(enabled=True),
        store=store,
        data_dir=Path("C:/unused-in-these-tests"),
        bus=EventBus(),
        client_factory=lambda _rag: client,  # type: ignore[arg-type,return-value]
        embedder_factory=lambda **_kw: embedder,  # type: ignore[arg-type]
    )
    store.add_source(str(corpus))
    sched = scheduler_for(
        store, service, clock=FakeClock(MORNING), rag=rag, catch_up=False
    )
    before = fingerprint(corpus)
    await sched._fire(note="")

    assert embedder.batch_sizes, "the real walk really embedded — the law is asserted over a walk"
    assert client.upserted, "and really wrote points: derived data left, nothing else"
    last = store.last_run()
    assert last is not None
    # Two candidates (the txt and the md): the mp4 never reaches the walk at all — 161's
    # allow-list turns the tree into candidates before a byte is opened, and the fingerprint
    # below still covers it, because the law is about the tree, not about the candidate list.
    assert (last.seen, last.indexed) == (2, 2)
    assert fingerprint(corpus) == before, "size, mtime and digest unchanged for every file"
