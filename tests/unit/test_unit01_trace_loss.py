"""Critical trace records survive overload and storage outages, and every loss that remains is counted and visible."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from hft_platform.diagnostics import trace as trace_module
from hft_platform.diagnostics.trace import GAP_STAGE, OPEN_MARKER_PREFIX, DecisionTraceSampler
from hft_platform.observability.metrics import MetricsRegistry


def _records(directory: Path) -> list[dict]:
    return [json.loads(line) for path in directory.glob("*.jsonl") for line in path.read_text().splitlines()]


def _ids(directory: Path, stage: str) -> list[str]:
    return [record["trace_id"] for record in _records(directory) if record["stage"] == stage]


def _lost(reason: str) -> float:
    return MetricsRegistry.get().trace_critical_records_lost_total.labels(reason=reason)._value.get()


def _wait_until(condition, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.002)


@pytest.fixture
def storage(monkeypatch):
    """Gate and break the real writer: ``open_gate`` blocks it, ``broken`` makes it raise OSError."""

    class Storage:
        open_gate = threading.Event()
        entered = threading.Event()
        broken = False

    state = Storage()
    state.open_gate = threading.Event()
    state.entered = threading.Event()
    state.open_gate.set()
    original = DecisionTraceSampler._write_record

    def write(self, **kwargs):
        state.entered.set()
        assert state.open_gate.wait(timeout=10)
        if state.broken:
            raise OSError("no space left on device")
        original(self, **kwargs)

    monkeypatch.setattr(DecisionTraceSampler, "_write_record", write)
    monkeypatch.setattr(trace_module, "WRITER_ERROR_BACKOFF_S", 0.01)
    return state


def test_critical_record_is_kept_while_another_thread_holds_the_producer_lock(tmp_path):
    sampler = DecisionTraceSampler(True, 100, str(tmp_path), 10_000_000)
    with sampler._lock:
        sampler.emit_always(stage="risk_reject", trace_id="contended", payload={})
    assert sampler.close()
    assert _ids(tmp_path, "risk_reject") == ["contended"]
    assert sampler.dropped_total == 0


def test_flood_of_ordinary_events_does_not_displace_critical_records(tmp_path, storage):
    dropped = MetricsRegistry.get().trace_buffer_dropped_total.labels(reason="full")
    before = dropped._value.get()
    sampler = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000, buffer_capacity=4)
    storage.open_gate.clear()
    for i in range(50):
        sampler.emit(stage="market_event", trace_id=str(i), payload={})
    for i in range(50):
        sampler.emit(stage="order_dispatch_ok", trace_id=str(i), payload={})
    storage.open_gate.set()
    assert sampler.close()
    assert _ids(tmp_path, "order_dispatch_ok") == [str(i) for i in range(50)]
    assert dropped._value.get() == before + sampler._full_drops > before
    assert sampler.critical_lost_total == 0


def test_concurrent_producers_lose_and_duplicate_nothing(tmp_path):
    sampler = DecisionTraceSampler(True, 100, str(tmp_path), 100_000_000)

    def produce(worker: int) -> None:
        for i in range(500):
            sampler.emit_always(stage="order_dispatch_start", trace_id=f"{worker}-{i}", payload={})

    threads = [threading.Thread(target=produce, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sampler.close(timeout=30)
    written = _ids(tmp_path, "order_dispatch_start")
    assert sorted(written) == sorted(f"{n}-{i}" for n in range(8) for i in range(500))
    assert sampler.accepted_total == sampler.written_total == 4000


def test_full_critical_lane_counts_every_loss_and_marks_the_gap_in_the_file(tmp_path, storage):
    lost = MetricsRegistry.get().trace_critical_records_lost_total.labels(reason="full")
    before = lost._value.get()
    sampler = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000, critical_capacity=3)
    storage.open_gate.clear()
    sampler.emit_always(stage="fill", trace_id="first", payload={})
    assert storage.entered.wait(timeout=5)
    for i in range(10):
        sampler.emit_always(stage="fill", trace_id=str(i), payload={})
    assert len(sampler._critical) == 3
    storage.open_gate.set()
    assert sampler.close()
    assert _ids(tmp_path, "fill") == ["first", "0", "1", "2"]
    assert sampler.critical_lost_total == 7
    assert lost._value.get() == before + 7
    gaps = [record["payload"] for record in _records(tmp_path) if record["stage"] == GAP_STAGE]
    assert gaps == [{"lost": {"full": 7}}]


def test_storage_outage_keeps_every_record_in_order_until_it_recovers(tmp_path, storage):
    sampler = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000)
    retries = MetricsRegistry.get().trace_write_retries_total._value.get()
    storage.broken = True
    for i in range(20):
        sampler.emit_always(stage="order_reject", trace_id=str(i), payload={})
        sampler.emit(stage="market_event", trace_id=str(i), payload={})
    _wait_until(lambda: sampler.write_retries_total >= 3)
    assert sampler.write_failing
    assert not sampler.flush(timeout=5)
    assert sampler.written_total == 0
    storage.broken = False
    _wait_until(lambda: sampler.completed_total == 40)
    assert not sampler.write_failing
    assert sampler.close()
    assert _ids(tmp_path, "order_reject") == [str(i) for i in range(20)]
    assert _ids(tmp_path, "market_event") == [str(i) for i in range(20)]
    assert sampler.write_errors_total == 0
    assert MetricsRegistry.get().trace_write_retries_total._value.get() >= retries + 3


def test_close_during_an_outage_counts_the_records_it_gives_up(tmp_path, storage):
    before = _lost("write")
    errors = MetricsRegistry.get().trace_write_errors_total
    errors_before = errors._value.get()
    sampler = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000)
    storage.broken = True
    for i in range(5):
        sampler.emit_always(stage="fill", trace_id=str(i), payload={})
    assert not sampler.close()
    assert sampler.critical_lost_total == sampler.write_errors_total == 5
    assert _lost("write") == before + 5
    assert errors._value.get() == errors_before + 5


def test_critical_record_after_close_is_counted(tmp_path):
    before = _lost("closed")
    sampler = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000)
    assert sampler.close()
    sampler.emit_always(stage="fill", trace_id="late", payload={})
    assert sampler.critical_lost_total == 1
    assert _lost("closed") == before + 1


def test_critical_record_that_races_with_close_is_counted(tmp_path, monkeypatch):
    before = _lost("closed")
    sampler = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000)

    def close_before_the_append() -> int:
        sampler.close()
        return 1

    monkeypatch.setattr(trace_module.timebase, "now_ns", close_before_the_append)
    sampler.emit_always(stage="fill", trace_id="racing", payload={})
    assert _ids(tmp_path, "fill") == []
    assert sampler.critical_lost_total == 1
    assert _lost("closed") == before + 1


def test_unserializable_payload_keeps_the_critical_identity(tmp_path):
    before = _lost("payload")
    sampler = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000)
    cycle: dict = {}
    cycle["self"] = cycle
    sampler.emit_always(stage="fill", trace_id="cyclic", payload=cycle)
    assert sampler.close()
    kept = [record for record in _records(tmp_path) if record["stage"] == "fill"]
    assert [record["trace_id"] for record in kept] == ["cyclic"]
    assert "payload_error" in kept[0]["payload"]
    assert _lost("payload") == before + 1


def test_partial_write_leaves_no_torn_line(tmp_path, monkeypatch):
    monkeypatch.setattr(trace_module, "WRITER_ERROR_BACKOFF_S", 0.01)
    real_open = Path.open
    failures = [1]

    class HalfWriter:
        def __init__(self, stream):
            self._stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._stream.close()

        def __getattr__(self, name):
            return getattr(self._stream, name)

        def write(self, data):
            if failures:
                failures.pop()
                return self._stream.write(data[: len(data) // 2])
            return self._stream.write(data)

    def opening(self, mode="r", *args, **kwargs):
        stream = real_open(self, mode, *args, **kwargs)
        return HalfWriter(stream) if mode == "ab" else stream

    monkeypatch.setattr(Path, "open", opening)
    sampler = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000)
    sampler.emit_always(stage="fill", trace_id="torn", payload={})
    _wait_until(lambda: sampler.written_total == 1)
    assert sampler.close()
    assert _ids(tmp_path, "fill") == ["torn"]
    assert sampler.write_retries_total == 1


def test_next_start_reports_a_process_that_died_without_draining(tmp_path):
    script = (
        "import os, sys\n"
        "from hft_platform.diagnostics.trace import DecisionTraceSampler\n"
        "sampler = DecisionTraceSampler(True, 1, sys.argv[1], 10_000_000)\n"
        "sampler.emit_always(stage='fill', trace_id='before-crash', payload={})\n"
        "assert sampler.flush()\n"
        "os._exit(9)\n"
    )
    died = subprocess.run([sys.executable, "-c", script, str(tmp_path)], capture_output=True, timeout=60)
    assert died.returncode == 9, died.stderr.decode()
    assert len(list(tmp_path.glob(f"{OPEN_MARKER_PREFIX}*"))) == 1
    unclean = MetricsRegistry.get().trace_unclean_shutdowns_total
    before = unclean._value.get()
    sampler = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000)
    sampler.emit_always(stage="fill", trace_id="after-restart", payload={})
    assert sampler.close()
    assert unclean._value.get() == before + 1
    assert sorted(_ids(tmp_path, "fill")) == ["after-restart", "before-crash"]
    assert {"lost": {"unclean_shutdown": 1}} in [r["payload"] for r in _records(tmp_path) if r["stage"] == GAP_STAGE]
    assert list(tmp_path.glob(f"{OPEN_MARKER_PREFIX}*")) == []


def test_marker_of_a_live_sampler_is_not_reported(tmp_path):
    unclean = MetricsRegistry.get().trace_unclean_shutdowns_total
    before = unclean._value.get()
    first = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000)
    first.emit_always(stage="fill", trace_id="live", payload={})
    assert first.flush()
    second = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000)
    assert second.close()
    assert unclean._value.get() == before
    assert first.close()


@pytest.mark.parametrize("configured,expected", [("invalid", 65_536), ("0", 1), ("7", 7)])
def test_critical_capacity_is_bounded_configuration(monkeypatch, tmp_path, configured, expected):
    monkeypatch.setenv("HFT_DIAG_TRACE_CRITICAL_CAPACITY", configured)
    monkeypatch.setenv("HFT_DIAG_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("HFT_DIAG_TRACE_ENABLED", "1")
    sampler = DecisionTraceSampler.from_env()
    assert sampler.critical_capacity == expected
    assert sampler.close()


def test_every_order_bearing_emitter_uses_a_declared_critical_stage():
    from scripts.roadmap import unit01_causal_probe

    inventory = unit01_causal_probe.emitter_inventory()
    assert inventory["undeclared_critical"] == []
    assert inventory["critical_without_emitter"] == sorted(unit01_causal_probe.STAGES_WITHOUT_EMITTER)
    assert set(inventory["critical_sites"]) >= unit01_causal_probe.ORDER_STAGES | {"halt_change", "critical_fault"}


def test_causal_probe_failure_cases_lose_nothing_uncounted():
    from scripts.roadmap import unit01_causal_probe

    cases = unit01_causal_probe.failure_cases(population_size=40)
    assert {name: case["uncounted"] for name, case in cases.items()} == dict.fromkeys(cases, 0)
    assert cases["overload"]["lost"] == cases["writer_failure"]["lost"] == 0
    assert cases["lane_full"]["lost"] > 0 and cases["shutdown_failure"]["lost"] > 0
