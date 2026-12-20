"""A background loop survives one failing pass (HFT-T001).

THESHOW 2026-12-13: the contract-refresh thread died on its first error while its running flag and
liveness gauge still said it was alive. HFT-T001 (scripts/check_discipline.py) now rejects a thread
target whose loop is not protected by a try/except Exception inside it. These tests pin the loops that
rule made us guard: each makes one pass raise and asserts the thread is still looping afterwards.
"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

from hft_platform.diagnostics import trace as trace_module
from hft_platform.diagnostics.trace import DecisionTraceSampler
from hft_platform.feed_adapter._base.quote_runtime import BaseQuoteWatchdog
from hft_platform.recorder.wal_scheduler import WALScheduler
from hft_platform.recorder.writer import DataWriter

_WAIT_S = 5.0


# --------------------------------------------------------------------------- #
# BaseQuoteWatchdog                                                            #
# --------------------------------------------------------------------------- #


def test_base_watchdog_survives_an_on_stall_callback_that_raises():
    calls: list[float] = []
    second_call = threading.Event()

    def on_stall(gap_s: float) -> None:
        calls.append(gap_s)
        if len(calls) == 1:
            raise RuntimeError("handler bug")
        second_call.set()

    watchdog = BaseQuoteWatchdog(timeout_s=0.02, on_stall=on_stall, check_interval_s=0.01)
    watchdog.notify_data()
    watchdog.start()
    try:
        assert second_call.wait(timeout=_WAIT_S), "the watchdog ended after its first on_stall error"
        assert watchdog.is_running
        assert watchdog._thread is not None and watchdog._thread.is_alive()
    finally:
        watchdog.stop()


# --------------------------------------------------------------------------- #
# DataWriter heartbeat                                                         #
# --------------------------------------------------------------------------- #


def _heartbeat_writer(tmp_path) -> DataWriter:
    with patch.dict("os.environ", {"HFT_CLICKHOUSE_ENABLED": "1", "HFT_CH_HEARTBEAT_INTERVAL_S": "0.01"}):
        writer = DataWriter(wal_dir=str(tmp_path))
    writer.connected = True
    writer.ch_enabled = True
    writer.ch_client = MagicMock()
    writer.metrics = MagicMock()
    return writer


def test_heartbeat_loop_survives_an_error_in_one_pass(tmp_path):
    writer = _heartbeat_writer(tmp_path)
    passes: list[int] = []
    third_pass = threading.Event()

    def flaky_check() -> bool:
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("check blew up")
        if len(passes) >= 3:
            third_pass.set()
        return True

    writer._do_heartbeat_check = flaky_check  # type: ignore[method-assign]
    writer._start_heartbeat_thread()
    thread = writer._heartbeat_thread
    assert thread is not None
    try:
        assert third_pass.wait(timeout=_WAIT_S), "the heartbeat ended after its first failing pass"
        assert thread.is_alive()
        assert writer._heartbeat_running is True
    finally:
        writer._heartbeat_running = False
        thread.join(timeout=_WAIT_S)
    assert not thread.is_alive()


def test_a_reconnect_that_cannot_be_scheduled_is_logged_not_raised_out_of_the_heartbeat_thread(tmp_path, monkeypatch):
    unhandled: list[BaseException | None] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: unhandled.append(args.exc_value))
    writer = _heartbeat_writer(tmp_path)
    writer.ch_client.command.side_effect = RuntimeError("clickhouse down")

    with patch.object(writer, "_schedule_reconnect", side_effect=RuntimeError("cannot schedule")):
        writer._start_heartbeat_thread()
        thread = writer._heartbeat_thread
        assert thread is not None
        thread.join(timeout=_WAIT_S)

    assert not thread.is_alive()
    assert unhandled == [], "the error left the thread as an unhandled exception instead of being logged"
    assert writer.connected is False
    assert writer._heartbeat_running is False


# --------------------------------------------------------------------------- #
# WALScheduler                                                                 #
# --------------------------------------------------------------------------- #


def test_wal_scheduler_survives_a_failing_interval_read(monkeypatch):
    """The scheduler thread is stepped one pass at a time: each pass ends in a sleep the test releases."""
    scheduler = WALScheduler(MagicMock())
    checks: list[int] = []
    pass_ended = threading.Semaphore(0)
    next_pass = threading.Semaphore(0)
    intervals = iter([RuntimeError("calendar unreadable"), 1.0, 1.0])

    def check_and_flush() -> None:
        checks.append(1)

    def get_check_interval() -> float:
        value = next(intervals, 1.0)
        if isinstance(value, Exception):
            raise value
        return value

    def sleep_until_next_pass(_seconds: float) -> None:
        pass_ended.release()
        next_pass.acquire(timeout=_WAIT_S)

    monkeypatch.setattr(scheduler, "_check_and_flush", check_and_flush)
    monkeypatch.setattr(scheduler, "_get_check_interval", get_check_interval)
    monkeypatch.setattr(scheduler, "_sleep_while_running", sleep_until_next_pass)
    scheduler.start()
    thread = scheduler._thread
    assert thread is not None
    try:
        for finished in (1, 2, 3):
            assert pass_ended.acquire(timeout=_WAIT_S), f"the scheduler ended before pass {finished} was over"
            if finished < 3:
                next_pass.release()
        assert len(checks) == 3
        assert thread.is_alive()
        assert scheduler.running is True
    finally:
        scheduler._running = False
        next_pass.release()
        scheduler.stop()
    assert not thread.is_alive()


def test_wal_scheduler_sleep_honours_stop_within_a_step(monkeypatch):
    """The sleep helper the loop now uses keeps the old behaviour: one-second steps, stopped by the flag."""
    slept: list[float] = []
    monkeypatch.setattr("hft_platform.recorder.wal_scheduler.time.sleep", slept.append)
    scheduler = WALScheduler(MagicMock())
    scheduler._running = True

    scheduler._sleep_while_running(3.9)
    assert slept == [1.0, 1.0, 1.0]

    slept.clear()
    scheduler._running = False
    scheduler._sleep_while_running(3600.0)
    assert slept == []


# --------------------------------------------------------------------------- #
# DecisionTraceSampler writer                                                  #
# --------------------------------------------------------------------------- #


def test_trace_writer_survives_a_failing_cycle_and_keeps_draining(tmp_path, monkeypatch):
    cycles: list[int] = []
    real = DecisionTraceSampler._publish_drop_metrics

    def flaky(self: DecisionTraceSampler) -> None:
        cycles.append(1)
        if len(cycles) == 1:
            raise RuntimeError("metrics registry broke")
        real(self)

    monkeypatch.setattr(DecisionTraceSampler, "_publish_drop_metrics", flaky)
    monkeypatch.setattr(trace_module, "WRITER_ERROR_BACKOFF_S", 0.01)
    sampler = DecisionTraceSampler(enabled=True, sample_every=1, out_dir=str(tmp_path), max_bytes_per_file=1_000_000)
    try:
        sampler.emit(stage="gateway_reject", trace_id="t1", payload={"reason": "X"})
        deadline = time.monotonic() + _WAIT_S
        while sampler.written_total < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sampler.written_total == 1, "the writer ended after its first failing cycle"
        assert sampler._worker is not None and sampler._worker.is_alive()
        assert sampler.write_errors_total == 1
    finally:
        sampler.close()
