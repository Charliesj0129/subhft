"""``guard_wal_timer_threads`` ends a ``WALBatchWriter`` timer thread with its test.

Without the guard, ``stop()`` joins for 5 s on a timer thread that is inside a
60 s ``time.sleep``, gives up, and leaves the thread running: 33 leaked threads
from ``test_wal_coverage.py`` alone, each one a hot loop for any later test that
patches ``time.sleep`` for the whole process (CI saw ``call_count == 1989``).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from hft_platform.recorder import wal as wal_module
from hft_platform.recorder.wal import WALBatchWriter
from tests.unit import wal_timer_guard
from tests.unit.wal_timer_guard import TIMER_THREAD_NAME, guard_wal_timer_threads, join_thread

LONG_INTERVAL_MS = "60000"
PROMPT_STOP_S = 2.0


@pytest.fixture(autouse=True)
def _wal_timer_threads_end_with_the_test(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    yield from guard_wal_timer_threads(monkeypatch)


@pytest.fixture(autouse=True)
def _long_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", LONG_INTERVAL_MS)


def test_stop_ends_the_timer_thread_when_the_interval_is_long(tmp_path: Path) -> None:
    writer = WALBatchWriter(str(tmp_path))
    thread = writer._timer_thread
    assert thread.name == TIMER_THREAD_NAME
    assert thread.is_alive()

    started = time.perf_counter()
    writer.stop()
    elapsed = time.perf_counter() - started

    assert not thread.is_alive()
    assert elapsed < PROMPT_STOP_S


def test_a_thread_other_than_the_timer_sleeps_for_real() -> None:
    elapsed: list[float] = []

    def nap() -> None:
        started = time.perf_counter()
        wal_module.time.sleep(0.03)
        elapsed.append(time.perf_counter() - started)

    worker = threading.Thread(target=nap, name="not-the-wal-timer")
    worker.start()
    join_thread(worker, 2.0)

    assert not worker.is_alive()
    assert elapsed and elapsed[0] >= 0.025


def test_join_goes_on_when_a_timed_join_ends_early() -> None:
    class EarlyJoin(threading.Thread):
        joins = 0

        def join(self, timeout: float | None = None) -> None:
            self.joins += 1
            if self.joins > 1:
                release.set()
                super().join(timeout)

    release = threading.Event()
    thread = EarlyJoin(target=release.wait, daemon=True)
    thread.start()
    join_thread(thread, 5.0)

    assert not thread.is_alive()
    assert thread.joins > 1


def test_guard_rebinds_only_the_wal_module_clock() -> None:
    assert wal_module.time is not time
    assert wal_module.time.monotonic is time.monotonic
    assert wal_module.time.sleep is not time.sleep


def test_a_writer_class_left_behind_by_a_module_reload_is_guarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reloaded = type(
        "WALBatchWriter",
        (),
        {name: value for name, value in vars(WALBatchWriter).items() if name not in {"__dict__", "__weakref__"}},
    )
    monkeypatch.setattr(wal_module, "WALBatchWriter", reloaded)
    nested = guard_wal_timer_threads(monkeypatch)
    next(nested)
    writer = reloaded(str(tmp_path))
    thread = writer._timer_thread

    started = time.perf_counter()
    writer.stop()
    elapsed = time.perf_counter() - started
    next(nested, None)

    assert not thread.is_alive()
    assert elapsed < PROMPT_STOP_S


def test_guard_reports_a_timer_thread_it_cannot_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wal_timer_guard, "JOIN_TIMEOUT_S", 0.05)
    release = threading.Event()
    nested = guard_wal_timer_threads(monkeypatch)
    next(nested)
    stuck = threading.Thread(target=release.wait, name=TIMER_THREAD_NAME, daemon=True)
    stuck.start()
    try:
        with pytest.raises(AssertionError, match="outlived its test"):
            next(nested)
    finally:
        release.set()
        join_thread(stuck, 2.0)

    assert not stuck.is_alive()
