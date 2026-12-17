"""The performance panel's data path: the engine's ``/metrics`` in, one ``perf.status`` out.

Every expectation here is pinned to a payload read off the engine actually running on this
machine on 2026-10-17 (Strata 0.1.43, an RTX 4090 and a Threadripper 3970X), not to a schema
anyone guessed at. Three things that payload does are load-bearing and easy to get wrong, so
they are asserted rather than noticed later:

* an idle engine sends ``null`` for the whole ``live`` block — no decode rate, no context
  count — and a panel that printed zeros there would be reporting measurements it never made;
* the history arrays hold ``null`` where the engine took no sample (6 of the last 8 prefill
  samples, measured), and those have to survive to the graph as gaps;
* the request log is newest-first, which is why ``requests[0]`` is the one that answers for
  the context when nothing is generating.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest

from maximus.agent.runtime import TurnRuntime
from maximus.config import ServerConfig
from maximus.llm import strata as strata_module
from maximus.llm.strata import StrataProvider
from maximus.llm.types import PerfHistory, PerfSnapshot
from maximus.server.bus import EventBus
from maximus.settings import LIVE_FIELDS
from tests.conftest import FakeProvider, collect, types_of, wait_for

# --------------------------------------------------------------------- the measured payload

MEASURED: dict[str, Any] = {
    "engine": {
        "model": "qwen3.8-flash-next-iq3_s",
        "version": "0.1.43",
        "max_context": 262144,
        "context": 262144,
        "kv": "int8",
        "vram_free_mib": 388,
    },
    "live": {
        "state": "generating",
        "queued": 0,
        "phase": "writing a tool call: Agent",
        "prompt_tokens": 154467,
        "prompt_read": 728,
        "prompt_total": 154467,
        "generated": 1608,
        "max_tokens": 32000,
        "elapsed_s": 57.1,
        "tok_s": 119.6,
        "tok_s_mean": 101.0,
        "prefill_tok_s_mean": 3756.5,
        "tok_s_window_s": 2.0,
    },
    "hardware": {
        "gpu_util": 99,
        "gpu_mem_used": 25283641344,
        "gpu_mem_total": 25757220864,
        "gpu_temp": 42,
        "gpu_power": 223.306,
        "gpu_power_limit": 480.0,
        "gpu_pcie_rx_mb": 10458.09,
        "cpu": 57.2,
        "ram_used": 118318522368,
        "ram_total": 274764599296,
        "disk_read_mb": 2.775,
        "disk_write_mb": 0.393,
        "tok_s": 117.29,
        "prefill_tok_s_mean": 0.0,
    },
    "hardware_static": {
        "gpu_name": "NVIDIA GeForce RTX 4090",
        "gpu_count": 1,
        "cpu_name": "AMD Ryzen Threadripper 3970X 32-Core Processor",
        "cores": 32,
        "threads": 64,
        "psutil": True,
    },
    "history": {
        "gpu_util": [99.0] * 8,
        "gpu_mem_used": [25283641344.0] * 8,
        "gpu_temp": [42.0] * 8,
        "gpu_power": [223.3] * 8,
        "gpu_pcie_rx_mb": [10458.09] * 8,
        "cpu": [57.2] * 8,
        "ram_used": [118318522368.0] * 8,
        "disk_read_mb": [2.775] * 8,
        # Measured: the engine's own decode series carries 0.0 samples for the stretches when
        # nothing was generating — a real reading of "no tokens this window".
        "tok_s": [100.23, 0.0, 111.7, 85.11, 109.39, 119.3, 118.0, 117.29],
        # Measured: 6 nulls in the last 8 samples while idle. Not zeros. Gaps.
        "prefill_tok_s_mean": [3756.5, None, None, None, None, None, None, 3102.4],
    },
    # Newest first — measured by reading the `time` field down the list.
    "requests": [
        {
            "time": 1792227596.19,
            "duration_s": 5.2,
            "finish": "stop",
            "prompt_tokens": 91420,
            "prompt_total": 91420,
            "output_tokens": 479,
            "decode_tok_s": 116.7,
        },
        {"time": 1792227492.13, "prompt_total": 4541, "decode_tok_s": 101.2},
    ],
    "totals": {"requests": 806, "output_tokens": 413676},
    "time": 1792227601.67,
}


def provider_for(
    payload: Any,
    *,
    status: int = 200,
    raise_exc: Exception | None = None,
    then: list[Any] | None = None,
) -> StrataProvider:
    """A provider whose transport answers with a canned body, so the parsing is what is tested.

    ``then`` is what the *next* reads answer with, in order: two reads of a ring buffer that has
    moved are the only way the engine's sample period can be measured, and a test about that
    needs the second read to be a different body. The last body repeats once they are used up.
    """
    reads = [payload, *(then or [])]

    def handler(request: httpx.Request) -> httpx.Response:
        if raise_exc is not None:
            raise raise_exc
        if request.url.path == "/metrics":
            body = reads.pop(0) if len(reads) > 1 else reads[0]
            return httpx.Response(status, json=body)
        # What this engine really answers for a path it does not have — including `/monitor`,
        # the address the user was pointed at, which is a route in the engine's own web UI and
        # not one on its server.
        return httpx.Response(404, json={"error": {"message": "not found"}})

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:8080"
    )
    return StrataProvider("http://127.0.0.1:8080", client=client)


def health_provider(*, health: Any, status: Any) -> StrataProvider:
    """A provider answering ``/health`` and ``/status`` with canned bodies.

    ``health()`` reads both routes at once and folds them into one snapshot, so a test about what
    it does with a field it cannot read has to be able to put that field on either side.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        body = status if request.url.path == "/status" else health
        return httpx.Response(200, json=body)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:8080"
    )
    return StrataProvider("http://127.0.0.1:8080", client=client)


# ------------------------------------------------------------------------ reading the engine


async def test_the_measured_payload_becomes_every_number_the_panel_shows() -> None:
    provider = provider_for(MEASURED)
    try:
        snapshot = await provider.metrics()
    finally:
        await provider.close()

    assert snapshot.reachable is True
    assert snapshot.detail is None
    assert snapshot.model == "qwen3.8-flash-next-iq3_s"
    assert snapshot.version == "0.1.43"
    assert snapshot.gpu_name == "NVIDIA GeForce RTX 4090"
    assert snapshot.engine_state == "generating"
    assert snapshot.phase == "writing a tool call: Agent"
    assert snapshot.decode_tok_s == 119.6
    assert snapshot.prefill_tok_s == 3756.5
    assert snapshot.gpu_util == 99.0
    assert snapshot.gpu_temp_c == 42.0
    assert snapshot.gpu_power_w == 223.31
    assert snapshot.gpu_power_limit_w == 480.0
    assert snapshot.cpu_pct == 57.2
    assert snapshot.disk_read_mb_s == pytest.approx(2.775, abs=0.01)
    assert snapshot.pcie_rx_mb_s == 10458.09
    # Bytes to GiB, the way the engine's own monitor tab does it: 25 283 641 344 B is 23.55 GiB,
    # and calling it 25.28 GB on a 24 GiB card would look like the model had run out of room.
    assert snapshot.vram_used_gib == 23.55
    assert snapshot.vram_total_gib == 23.99
    assert snapshot.ram_used_gib == 110.19
    assert snapshot.ram_total_gib == 255.89
    # A running request answers for the context; the request log is not consulted.
    assert snapshot.context_used == 154467
    assert snapshot.context_max == 262144
    assert len(snapshot.history.gpu_util) == 8
    assert snapshot.history.decode_tok_s[1] == 0.0


async def test_an_idle_engine_reports_no_rate_rather_than_a_rate_of_zero() -> None:
    """Measured: every ``live`` field is null when nothing is generating.

    The tempting implementation — ``snapshot.decode_tok_s or 0.0`` — would put "0 t/s" on the
    panel, which reads as a throughput measurement and is actually "nothing is running".
    """
    idle = dict(MEASURED)
    idle["live"] = {
        "state": "idle",
        "queued": 0,
        "phase": None,
        "prompt_tokens": None,
        "prompt_total": None,
        "generated": None,
        "max_tokens": None,
        "elapsed_s": None,
        "tok_s": None,
        "prefill_tok_s_mean": None,
    }
    provider = provider_for(idle)
    try:
        snapshot = await provider.metrics()
    finally:
        await provider.close()

    assert snapshot.reachable is True
    assert snapshot.engine_state == "idle"
    assert snapshot.decode_tok_s is None
    assert snapshot.prefill_tok_s is None
    assert snapshot.phase is None
    # The hardware is still sampled while idle, and the last finished request still has a rate:
    # that is the difference between an idle engine and a dead one.
    assert snapshot.gpu_util == 99.0
    assert snapshot.last_decode_tok_s == 116.7
    # No live context count, so the newest entry in the request log answers — and the panel can
    # tell it is the recent past rather than now, because `engine_state` says idle.
    assert snapshot.context_used == 91420


async def test_a_live_context_count_of_zero_is_a_count_not_an_absence() -> None:
    """A reported zero must not be read as "no answer" (the audit's strata.py:214 finding).

    The chain that picks the context count was ``_int(live, "prompt_total") or _int(live,
    "prompt_tokens")``, and ``or`` treats a real 0 the way it treats a missing key: with the
    engine reporting a zero context on the live half and nothing on the other field, the whole
    expression landed on ``None`` and the next line filled it from the PREVIOUS request in the
    engine's log. The panel then printed a context fill that had nothing to do with what was
    running. This is the idle pin above pointed the other way: there a null must not become a
    zero; here a zero must not become a stale number.
    """
    zeroed = dict(MEASURED)
    live = dict(MEASURED["live"])
    live["prompt_total"] = 0
    live["prompt_tokens"] = None
    zeroed["live"] = live
    provider = provider_for(zeroed)
    try:
        snapshot = await provider.metrics()
    finally:
        await provider.close()

    assert snapshot.engine_state == MEASURED["live"]["state"]
    assert snapshot.context_used == 0, (
        "zero is the measurement, not a hole to fill from the request log (which says 91 420)"
    )


async def test_a_sample_the_engine_did_not_take_stays_a_gap() -> None:
    provider = provider_for(MEASURED)
    try:
        snapshot = await provider.metrics()
    finally:
        await provider.close()

    prefill = snapshot.history.prefill_tok_s
    assert prefill.count(None) == 6, "a null sample must not become a zero on the way in"
    assert prefill[0] == 3756.5
    assert prefill[-1] == 3102.4


async def test_an_engine_that_exposes_no_metrics_is_reachable_and_silent() -> None:
    """``/metrics`` answering 404 is a working engine with no instrument panel.

    The panel then has to say so. Reporting it unreachable would put a "server offline" reading
    on screen next to a chat that is streaming normally.
    """
    provider = provider_for({"error": {"message": "not found"}}, status=404)
    try:
        snapshot = await provider.metrics()
    finally:
        await provider.close()

    assert snapshot.reachable is True
    assert snapshot.detail == "this engine exposes no /metrics"
    assert snapshot.gpu_util is None
    assert snapshot.history.gpu_util == ()


async def test_an_unreachable_engine_is_a_reading_and_not_an_exception() -> None:
    provider = provider_for({}, raise_exc=httpx.ConnectError("connection refused"))
    try:
        snapshot = await provider.metrics()
    finally:
        await provider.close()

    assert snapshot.reachable is False
    assert snapshot.detail == "ConnectError"
    assert snapshot.latency_ms is not None


async def test_a_body_that_is_not_the_expected_shape_yields_no_numbers() -> None:
    provider = provider_for({"engine": "not a mapping", "history": [1, 2, 3]})
    try:
        snapshot = await provider.metrics()
    finally:
        await provider.close()

    assert snapshot.reachable is True
    assert snapshot.model is None
    assert snapshot.history.gpu_util == ()


# --------------------------------------------------------------------- the health reading


async def test_an_engine_answering_in_fields_this_build_cannot_read_is_still_reachable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``/health`` and ``/status`` are read unexamined, and the contract is that this never raises.

    The status chip and the startup probe both call ``health()``, and both treat its answer as a
    state. An engine upgrade that changes one field's shape — ``phase`` from a sentence into an
    object, say — is refused by the snapshot model, and the refusal used to escape the call: the
    reading did not go "unreachable", it went nowhere, because the caller had no exception to
    catch. Measured against the pre-fix code with the guard removed, the same bodies raise
    ``ValidationError`` out of ``health()``. The engine answered; what this build has to say is
    that it could not read what it said.
    """
    provider = health_provider(
        health={"loaded": True, "model": "qwen3.8-flash-next-iq3_s", "max_context": 262144},
        status={"busy": True, "queued": "two", "phase": {"name": "writing a tool call"}},
    )
    try:
        with caplog.at_level(logging.WARNING, logger="maximus.llm"):
            snapshot = await provider.health()
    finally:
        await provider.close()

    assert snapshot.reachable is True, "the engine did answer — only the fields are unreadable"
    assert snapshot.detail == "the engine answered, but not in fields this build understands"
    assert snapshot.latency_ms is not None
    assert snapshot.phase is None and snapshot.queued is None, (
        "the fallback carries no numbers at all rather than half-parsed ones"
    )
    assert "unreadable shape" in caplog.text, "which field broke the read belongs in the log"


# ------------------------------------------------------------------ the engine's own cadence


class _Clock:
    """A clock the provider can be made to read, so a period can be asserted exactly."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _shifted(payload: dict[str, Any], shift: int, new: list[float]) -> dict[str, Any]:
    """The same ring buffer ``shift`` samples later: the head has advanced, the tail is new."""
    out = dict(payload)
    history = dict(payload["history"])
    history["gpu_util"] = list(payload["history"]["gpu_util"])[shift:] + new
    out["history"] = history
    return out


async def test_the_sample_period_is_measured_from_two_reads_and_never_assumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The engine never states how often it samples, so the period is a measurement here.

    The buffer is oldest-first, so the tail of the first read is the head of the second, shifted
    by however many samples landed in between: 3.0 s apart with a shift of 3 is 1.0 s per sample.
    Measured against the real engine on 2026-10-17 the same arithmetic gave 1.004 s and a 60.2 s
    window; an earlier read pair gave 1.076 s, which is why the number is not a constant.
    """
    clock = _Clock()
    monkeypatch.setattr(strata_module, "monotonic", clock)

    first = dict(
        MEASURED, history=dict(MEASURED["history"], gpu_util=[float(i) for i in range(8)])
    )
    moved = _shifted(first, 3, [8.0, 9.0, 10.0])
    provider = provider_for(first, then=[moved])
    try:
        opening = await provider.metrics()
        assert opening.sample_period_s is None, "one read shows no movement, so it states nothing"
        clock.now += 3.0
        second = await provider.metrics()
    finally:
        await provider.close()

    assert second.sample_period_s == 1.0
    assert second.window_s == 8.0, "8 samples at 1.0 s is an 8 second window, not a minute"

    # A provider that has only seen the second read has compared nothing, so it may not claim
    # a period either. The measurement belongs to the reader, not to the payload.
    alone = provider_for(moved)
    try:
        assert (await alone.metrics()).sample_period_s is None
    finally:
        await alone.close()


async def test_a_buffer_that_cannot_be_matched_leaves_the_period_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No run of matching samples means no claim about the window.

    A guessed period would print "about a minute of history" under a graph that might hold a
    minute or might hold an hour, and the one number a viewer uses to read a graph's shape is
    the one that would be wrong.
    """
    clock = _Clock()
    monkeypatch.setattr(strata_module, "monotonic", clock)
    unrelated = dict(
        MEASURED, history=dict(MEASURED["history"], gpu_util=[float(i) for i in range(8)])
    )
    provider = provider_for(MEASURED, then=[unrelated])
    try:
        await provider.metrics()
        clock.now += 5.0
        second = await provider.metrics()
    finally:
        await provider.close()

    assert second.sample_period_s is None
    assert second.window_s is None


# ------------------------------------------------------------------------ the frame on the wire


async def test_the_panel_arrives_as_one_frame_carrying_its_history(bus: EventBus) -> None:
    provider = FakeProvider(
        [],
        perf=PerfSnapshot(
            reachable=True,
            model="fake-model-for-tests",
            gpu_util=99.0,
            vram_used_gib=23.54,
            context_used=154467,
            context_max=262144,
            history=PerfHistory(gpu_util=(1.0, 2.0, None, 4.0), decode_tok_s=(119.6,)),
            sample_period_s=1.0,
            window_s=4.0,
        ),
    )
    runtime = TurnRuntime(provider, bus, perf_interval_s=0.05)
    await runtime.refresh_perf()

    frames = [e for e in collect(bus) if e["type"] == "perf.status"]
    assert len(frames) == 1
    payload = frames[0]["payload"]
    assert payload["reachable"] is True
    assert payload["gpu_util"] == 99.0
    assert payload["vram_used_gib"] == 23.54
    assert payload["context_used"] == 154467
    assert payload["history"]["gpu_util"] == [1.0, 2.0, None, 4.0], "the gap must survive the wire"
    # `exclude_none` on the way out: a field this reading has no value for is absent, which is
    # how the UI tells "the engine did not say" apart from "the engine said zero".
    assert "phase" not in payload
    assert "detail" not in payload


async def test_an_engine_that_stops_answering_still_sends_a_frame(bus: EventBus) -> None:
    """No frame would leave the last reading frozen on screen, which a panel must never do.

    A stale gauge next to a live-looking chat is the failure mode this guards: the numbers stop
    moving and nothing on screen says why.
    """
    provider = FakeProvider([], perf=PerfSnapshot(reachable=False, detail="ConnectError"))
    runtime = TurnRuntime(provider, bus, perf_interval_s=0.05)
    await runtime.refresh_perf()

    frames = [e for e in collect(bus) if e["type"] == "perf.status"]
    assert len(frames) == 1
    assert frames[0]["payload"]["reachable"] is False
    assert frames[0]["payload"]["detail"] == "ConnectError"


async def test_the_frame_is_replayed_so_a_late_window_sees_the_generation(bus: EventBus) -> None:
    runtime = TurnRuntime(FakeProvider([]), bus, perf_interval_s=0.05)
    await runtime.refresh_perf()

    # Attaching at the cursor asks for only what the bus *buffered*, which is the difference
    # between a replayed surface and a moment that already passed.
    sub = bus.subscribe(replay_from=bus.last_seq - 1)
    replayed = [e.type for e in sub.replay]
    bus.unsubscribe(sub)
    assert replayed == ["perf.status"], "a window that connects mid-generation gets the reading"


async def test_the_poll_runs_on_a_task_that_stops_with_the_runtime(bus: EventBus) -> None:
    provider = FakeProvider([])
    runtime = TurnRuntime(provider, bus, health_interval_s=0.05, perf_interval_s=0.05)
    await runtime.start()
    assert provider.metrics_calls >= 1, "the first reading is taken before the loop starts"
    await wait_for(lambda: provider.metrics_calls >= 3)
    await runtime.stop()

    settled = provider.metrics_calls
    await asyncio.sleep(0.2)
    assert provider.metrics_calls == settled, "stop() must end the poll, not leave it reading"
    assert "perf.status" in types_of(collect(bus))


async def test_a_metrics_provider_that_raises_is_reported_and_the_loop_survives(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider([])
    monkeypatch.setattr(provider, "metrics", _explode)
    runtime = TurnRuntime(provider, bus, perf_interval_s=0.05)
    await runtime.start()
    await wait_for(lambda: any(e["type"] == "perf.status" for e in collect(bus)))
    await runtime.stop()

    frames = [e for e in collect(bus) if e["type"] == "perf.status"]
    assert frames[-1]["payload"]["reachable"] is False
    assert frames[-1]["payload"]["detail"] == "RuntimeError"


async def _explode() -> PerfSnapshot:
    raise RuntimeError("the metrics reader crashed")


# ---------------------------------------------------------------------------- live settings


def test_the_poll_rate_is_an_offered_live_setting(tmp_path: Path) -> None:
    """Someone watching a graph that updates too slowly should not have to restart the app."""
    from tests.test_settings import service_at

    service, _runtime = service_at(tmp_path)
    assert "server.perf_interval_s" in LIVE_FIELDS

    report = service.update({"server.perf_interval_s": 0.75})
    assert report.changed == {"server.perf_interval_s": 0.75}
    assert report.persisted is True

    described = {d.path: d for d in service.describe()}
    assert described["server.perf_interval_s"].live is True
    assert described["server.perf_interval_s"].value == 0.75


async def test_a_faster_poll_rate_is_adopted_by_the_loop_that_is_already_running(
    bus: EventBus,
) -> None:
    """The claim "live" has to be tested, not asserted from a field.

    Asserted by counting readings: the loop started at the shipped 2 s and was then told 0.05 s,
    so three readings inside three seconds is only possible if the running loop re-reads its
    interval on each sleep.
    """
    runtime = TurnRuntime(FakeProvider(), bus, perf_interval_s=2.0)
    await runtime.start()
    try:
        runtime.apply_perf_interval(0.05)
        await wait_for(lambda: _perf_count(bus) >= 3, timeout_s=3.0)
    finally:
        await runtime.stop()


def _perf_count(bus: EventBus) -> int:
    return sum(1 for e in collect(bus) if e["type"] == "perf.status")


def test_the_poll_rate_cannot_be_set_to_a_rate_that_would_hammer_the_engine() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ServerConfig(perf_interval_s=0.05)
    with pytest.raises(ValidationError):
        ServerConfig(perf_interval_s=600.0)
