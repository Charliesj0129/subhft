"""Each critical fault is detected from its real signal, once, without the detector acting on the platform."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.diagnostics import trace as trace_module
from hft_platform.diagnostics.trace import DecisionTraceSampler
from hft_platform.observability import fault_detector as module
from hft_platform.observability.fault_detector import CriticalFaultDetector, LoopStallProbe
from hft_platform.observability.metrics import CRITICAL_FAULTS, MetricsRegistry
from hft_platform.risk.ledger_journal import LedgerJournal
from hft_platform.risk.storm_guard import StormGuard


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class FakeLoop:
    """Hold scheduled callbacks until the test lets the loop run."""

    def __init__(self) -> None:
        self.pending: list = []
        self.closed = False

    def call_soon_threadsafe(self, callback):
        if self.closed:
            raise RuntimeError("Event loop is closed")
        self.pending.append(callback)

    def run_pending(self) -> None:
        callbacks, self.pending = self.pending, []
        for callback in callbacks:
            callback()


def test_loop_stall_is_reported_while_it_lasts_with_one_ping_outstanding():
    clock, loop = Clock(), FakeLoop()
    probe = LoopStallProbe(loop, stall_s=0.06, clock=clock)
    assert probe() == {}
    loop.run_pending()
    clock.now += 0.02
    assert probe() == {}
    clock.now += 0.03
    assert probe() == {}
    clock.now += 0.029
    assert probe() == {}
    assert probe.due_in() == pytest.approx(0.001)
    clock.now += 0.001
    assert probe() == {"loop": 100.0}
    clock.now += 0.02
    assert list(probe()) == ["loop"]
    assert len(loop.pending) == 1
    assert probe.due_in() is None


def test_stall_that_ended_before_the_detector_could_run_is_still_reported():
    clock, loop = Clock(), FakeLoop()
    probe = LoopStallProbe(loop, stall_s=0.06, clock=clock)
    probe()
    clock.now += 0.2
    loop.run_pending()
    assert "loop" in probe()
    loop.run_pending()
    assert probe() == {}


def test_pause_of_every_thread_between_two_pings_is_reported_once():
    clock, loop = Clock(), FakeLoop()
    probe = LoopStallProbe(loop, stall_s=0.05, clock=clock)
    probe()
    loop.run_pending()
    clock.now += 0.12
    assert probe() == {"all_python_threads": 100.0}
    loop.run_pending()
    clock.now += 0.02
    assert probe() == {}


def test_closed_loop_is_a_fault():
    loop = FakeLoop()
    loop.closed = True
    assert list(LoopStallProbe(loop)()) == ["loop_closed"]


def test_fault_is_counted_once_and_cleared_without_a_second_detection():
    metrics = MetricsRegistry.get()
    detected = metrics.critical_fault_detected_total.labels(fault="journal_failure")
    active = metrics.critical_fault_active.labels(fault="journal_failure")
    bound = metrics.critical_fault_detection_bound_ms.labels(fault="journal_failure")
    subjects: dict[str, float | None] = {}
    seen = []
    detector = CriticalFaultDetector({"journal_failure": lambda: dict(subjects)}, on_fault=seen.append)
    before, bounds_before = detected._value.get(), bound._sum.get()
    checks_before = sum(bucket.get() for bucket in metrics.critical_fault_check_gap_ms._buckets)
    assert detector.check_once() == []
    subjects["admission:ring_full"] = None
    assert [d.subject for d in detector.check_once()] == ["admission:ring_full"]
    assert detector.check_once() == []
    assert sum(bucket.get() for bucket in metrics.critical_fault_check_gap_ms._buckets) == checks_before + 3
    assert detected._value.get() == before + 1
    assert bound._sum.get() > bounds_before
    assert active._value.get() == 1
    subjects.clear()
    detector.check_once()
    assert active._value.get() == 0
    subjects["admission:ring_full"] = None
    detector.check_once()
    assert [d.fault for d in seen] == ["journal_failure"] * 2


def test_detection_bound_is_the_time_since_the_fault_was_last_absent():
    clock = Clock()
    subjects: dict[str, float | None] = {}
    detector = CriticalFaultDetector({"stormguard_halt": lambda: dict(subjects)}, clock=clock)
    detector.check_once()
    clock.now += 0.02
    subjects["halt"] = None
    assert detector.check_once()[0].bound_s == pytest.approx(0.02)


def test_failing_probe_is_counted_and_does_not_hide_the_other_faults():
    errors = MetricsRegistry.get().critical_fault_probe_errors_total.labels(fault="feed_silence")
    before = errors._value.get()

    def broken():
        raise RuntimeError("probe broke")

    detector = CriticalFaultDetector({"feed_silence": broken, "stormguard_halt": lambda: {"halt": None}})
    assert [d.fault for d in detector.check_once()] == ["stormguard_halt"]
    assert errors._value.get() == before + 1


def test_undeclared_fault_name_is_refused():
    with pytest.raises(ValueError, match="undeclared"):
        CriticalFaultDetector({"surprise": dict})


@pytest.mark.asyncio
async def test_task_probe_separates_a_crash_from_a_halt_stop():
    async def crash():
        raise RuntimeError("dead")

    async def finish():
        return None

    async def stay():
        await asyncio.Event().wait()

    tasks = {name: asyncio.create_task(work()) for name, work in (("md", crash), ("order", finish), ("strat", stay))}
    tasks["checkpoint_writer"] = asyncio.create_task(crash())
    system = SimpleNamespace(
        running=True, tasks=tasks, _iter_supervised_services=lambda: [(n, n, None) for n in ("md", "order", "strat")]
    )
    probe = module.task_probe(system)
    await asyncio.sleep(0.01)
    assert set(probe()) == {"md", "checkpoint_writer"}
    tasks["strat"].cancel()
    await asyncio.sleep(0.01)
    assert "strat" in probe()
    system.running = False
    assert probe() == {}


def test_thread_probe_reports_death_and_accepts_a_replacement():
    name = "unit01-critical-thread"
    probe = module.thread_probe(frozenset({name}))

    def start() -> tuple[threading.Thread, threading.Event]:
        release = threading.Event()
        thread = threading.Thread(target=release.wait, name=name, daemon=True)
        thread.start()
        return thread, release

    assert probe() == {}
    first, release_first = start()
    assert probe() == {}
    release_first.set()
    first.join()
    assert set(probe()) == {name}
    second, release_second = start()
    assert probe() == {}
    release_second.set()
    second.join()


def test_halt_probe_reads_the_real_storm_guard_and_changes_nothing():
    guard = StormGuard()
    probe = module.halt_probe(guard)
    assert probe() == {}
    guard.trigger_halt("synthetic")
    assert set(probe()) == {"halt"}
    assert guard.state == StormGuardState.HALT


def test_feed_silence_counts_from_the_threshold_and_not_before_the_open():
    clock = Clock()
    market = SimpleNamespace(open=False)
    md = SimpleNamespace(last_event_mono=10.0)
    guard = SimpleNamespace(_session_active=True, thresholds=SimpleNamespace(feed_gap_storm_s=1.0))
    probe = module.feed_probe(md, guard, lambda: market.open, clock)
    assert probe() == {}
    market.open = True
    assert probe() == {}
    clock.now += 0.9
    assert probe() == {}
    clock.now += 0.2
    assert probe() == {"all_symbols": 101.0}
    md.last_event_mono = clock.now
    assert probe() == {}


def test_session_probe_needs_a_login_first_and_counts_each_sdk_notice():
    quote, order = SimpleNamespace(logged_in=False), SimpleNamespace(logged_in=True)
    adapter = SimpleNamespace(consecutive_session_errors=0)
    notices = [0]
    probe = module.session_probe({"quote": quote, "order": order}, adapter, lambda: notices[0])
    assert probe() == {}
    order.logged_in = False
    assert set(probe()) == {"order_logged_out"}
    order.logged_in = True
    notices[0] = 1
    adapter.consecutive_session_errors = 3
    assert set(probe()) == {"sdk_session_down:1", "order_session_errors"}
    adapter.consecutive_session_errors = 0
    assert probe() == {}


def test_journal_probe_reads_a_real_failed_writer(tmp_path):
    writer = LedgerJournal(tmp_path / "pending.journal", exclusive=True)
    system = SimpleNamespace(
        risk_engine=SimpleNamespace(admission=SimpleNamespace(durable_journal=SimpleNamespace(_writer=writer))),
        hotpath_assembly=SimpleNamespace(journal=SimpleNamespace(drainer_error=None, _was_full=False)),
    )
    probe = module.journal_probe(system)
    assert probe() == {}
    writer._fail("fsync_error", OSError("disk"))
    system.hotpath_assembly.journal.drainer_error = OSError("disk")
    assert set(probe()) == {"admission:fsync_error", "hotpath:drainer"}
    writer.close()


def test_wal_probe_sees_each_failed_fallback_and_lost_fill():
    metrics = MetricsRegistry.get()
    recorder = SimpleNamespace(
        health_tracker=SimpleNamespace(state=SimpleNamespace(name="HEALTHY")),
        writer=SimpleNamespace(_wal_batch_writer=SimpleNamespace(_write_failing=False)),
    )
    probe = module.wal_probe(recorder, metrics)
    assert probe() == {}
    metrics.recorder_exec_wal_fallback_failure_total.labels(topic="fills").inc()
    first = set(probe())
    metrics.recorder_exec_wal_fallback_failure_total.labels(topic="fills").inc()
    second = set(probe())
    assert len(first) == len(second) == 1 and first != second
    metrics.exec_fill_data_loss_total.inc()
    recorder.writer._wal_batch_writer._write_failing = True
    recorder.health_tracker.state.name = "DATA_LOSS"
    assert {subject.split(":")[0] for subject in probe()} == {"fill_data_loss", "wal_batch_write", "recorder_data_loss"}


def test_trace_probe_sees_a_failing_writer_and_a_lost_record(tmp_path, monkeypatch):
    def broken(self, **kwargs):
        raise OSError("disk")

    monkeypatch.setattr(DecisionTraceSampler, "_write_record", broken)
    sampler = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000)
    monkeypatch.setattr(trace_module, "_SAMPLER", sampler)
    probe = module.trace_probe()
    assert probe() == {}
    sampler.emit_always(stage="fill", trace_id="x", payload={})
    assert not sampler.flush()
    assert set(probe()) == {"write_failing"}
    sampler._write_started = time.monotonic() - 2
    assert "write_blocked" in probe()
    assert not sampler.close()
    assert "records_lost:1" in probe()


def test_detection_writes_one_critical_trace_record(tmp_path, monkeypatch):
    sampler = DecisionTraceSampler(True, 100, str(tmp_path), 10_000_000)
    monkeypatch.setattr(trace_module, "_SAMPLER", sampler)
    CriticalFaultDetector({"stormguard_halt": lambda: {"halt": None}}).check_once()
    assert sampler.close()
    rows = [json.loads(line) for path in tmp_path.glob("*.jsonl") for line in path.read_text().splitlines()]
    assert [(row["stage"], row["payload"]["fault"]) for row in rows] == [("critical_fault", "stormguard_halt")]


def _system() -> SimpleNamespace:
    return SimpleNamespace(
        running=True,
        tasks={},
        order_mode="sim",
        md_client=SimpleNamespace(logged_in=True),
        order_client=SimpleNamespace(logged_in=True),
        order_adapter=SimpleNamespace(consecutive_session_errors=0),
        storm_guard=StormGuard(),
        md_service=SimpleNamespace(last_event_mono=time.monotonic()),
        recorder=SimpleNamespace(),
        _iter_supervised_services=lambda: [("md", "MarketDataService", None)],
    )


@pytest.mark.asyncio
async def test_built_detector_covers_every_declared_fault_and_detects_a_halt_live(monkeypatch):
    monkeypatch.setenv("HFT_FAULT_DETECT_ENABLED", "1")
    system = _system()
    caught = threading.Event()
    detector = module.build_fault_detector(
        system, asyncio.get_running_loop(), lambda d: caught.set() if d.fault == "stormguard_halt" else None
    )
    assert detector is not None
    assert set(detector._probes) == set(CRITICAL_FAULTS)
    running = MetricsRegistry.get().critical_fault_detector_running
    detector.start()
    try:
        assert running._value.get() == 1
        system.storm_guard.trigger_halt("synthetic")
        assert await asyncio.to_thread(caught.wait, 5)
    finally:
        detector.stop()
    assert running._value.get() == 0
    assert not any(thread.name == "critical-fault-detector" for thread in threading.enumerate())


def test_detector_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("HFT_FAULT_DETECT_ENABLED", "0")
    assert module.build_fault_detector(_system(), FakeLoop()) is None


@pytest.mark.asyncio
async def test_engine_starts_and_stops_the_detector_and_survives_its_failure(monkeypatch):
    from hft_platform.services.system import _start_fault_detector, _stop_fault_detector

    monkeypatch.setenv("HFT_FAULT_DETECT_ENABLED", "1")
    system = _system()
    _start_fault_detector(system)
    assert system._fault_detector._thread.is_alive()
    thread = system._fault_detector._thread
    _stop_fault_detector(system)
    assert not thread.is_alive()
    del system.md_client
    _start_fault_detector(system)
    assert system._fault_detector is None


def test_benchmark_smoke_detects_every_injected_fault():
    from scripts.roadmap import unit01_fault_detection

    report = unit01_fault_detection.run(samples=2, workers=1, seed=1)
    assert report["missed"] == 0
    assert set(report["faults"]) == set(unit01_fault_detection.INJECTIONS)
    assert {unit01_fault_detection.INJECTIONS[name].fault for name in report["faults"]} == set(CRITICAL_FAULTS)
