"""Keep ``WALBatchWriter`` timer threads from outliving the test that started them.

``WALBatchWriter.__init__`` starts a daemon thread named ``wal-batch-timer`` that
sleeps ``HFT_WAL_BATCH_INTERVAL_MS`` between flush checks. These tests set that
interval to 60 s or more so the timer never flushes mid-test, and then call
``stop()``. ``stop()`` clears ``_timer_running`` and joins for 5 s, but a thread
inside ``time.sleep(60.0)`` cannot be woken: the join times out, ``stop()``
returns, and the thread outlives the test. Per test that is 5 s of wasted wall
time and one live thread for the rest of the worker's life.

The leaked thread is not harmless. Any test that patches ``time.sleep`` for the
whole process turns every leaked timer into a hot loop; CI saw
``sleep_mock.call_count == 1989`` instead of 2 and a starved CPU timed out
``test_position_store_locked_reads.py``.

``guard_wal_timer_threads`` closes the leak for one test module, from an autouse
fixture:

- ``hft_platform.recorder.wal.time`` is rebound to a stub whose ``sleep`` parks the
  auto-started timer thread on an ``Event`` that ``stop()`` sets, so ``stop()``
  ends the thread at once. The thread still sleeps its whole interval
  otherwise: nothing else wakes it, so a test that rewinds ``_last_flush_ts``
  and drives ``_flush_timer_loop`` itself never races the background loop.
  Every other thread, and every other function of ``time``, is the real one.
- Every writer built during the test is remembered. At teardown any whose timer
  thread is still alive gets its own ``stop()`` (final flush included), and the
  fixture fails if a ``wal-batch-timer`` thread is still alive afterwards.
- A reload of the wal module by another test (``test_wal_disk_policy.py``) leaves
  two ``WALBatchWriter`` classes alive: the one test modules imported at
  collection and the one ``DataWriter`` imports at call time. Both are covered.
"""

from __future__ import annotations

import importlib
import threading
import time as _real_time
import weakref
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from hft_platform.recorder import wal as wal_module
from hft_platform.recorder.wal import WALBatchWriter

__all__ = ["guard_wal_timer_threads", "join_thread"]

TIMER_THREAD_NAME = "wal-batch-timer"
JOIN_TIMEOUT_S = 5.0

_REAL_SLEEP = _real_time.sleep
_PASSTHROUGH = tuple(name for name in dir(_real_time) if not name.startswith("_") and name != "sleep")
_WAL_MODULE_NAME = "hft_platform.recorder.wal"


def join_thread(thread: threading.Thread, timeout_s: float) -> None:
    """Join on the monotonic clock: one timed join can end early when the wall clock is stepped forward."""
    deadline = _real_time.monotonic() + timeout_s
    while thread.is_alive() and (left := deadline - _real_time.monotonic()) > 0:
        thread.join(timeout=left)


def guard_wal_timer_threads(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    writers: list[Any] = []
    timer_threads: weakref.WeakKeyDictionary[Any, threading.Thread] = weakref.WeakKeyDictionary()
    wakeups: weakref.WeakKeyDictionary[threading.Thread, threading.Event] = weakref.WeakKeyDictionary()

    def sleep(seconds: float) -> None:
        thread = threading.current_thread()
        if thread.name != TIMER_THREAD_NAME:
            _REAL_SLEEP(seconds)
            return
        wakeups.setdefault(thread, threading.Event()).wait(seconds)

    def instrument(writer_cls: type) -> None:
        real_init = writer_cls.__init__
        real_stop = writer_cls.stop

        def init(self: Any, *args: Any, **kwargs: Any) -> None:
            real_init(self, *args, **kwargs)
            writers.append(self)
            timer_threads[self] = self._timer_thread

        def stop(self: Any) -> None:
            self._timer_running = False
            for thread in (timer_threads.get(self), getattr(self, "_timer_thread", None)):
                if thread is not None:
                    wakeups.setdefault(thread, threading.Event()).set()
            real_stop(self)

        monkeypatch.setattr(writer_cls, "__init__", init)
        monkeypatch.setattr(writer_cls, "stop", stop)

    stub = SimpleNamespace(**{name: getattr(_real_time, name) for name in _PASSTHROUGH})
    stub.sleep = sleep
    current_module = importlib.import_module(_WAL_MODULE_NAME)
    for module in {id(m): m for m in (wal_module, current_module)}.values():
        monkeypatch.setattr(module, "time", stub)
    for writer_cls in {id(c): c for c in (WALBatchWriter, current_module.WALBatchWriter)}.values():
        instrument(writer_cls)
    before = set(threading.enumerate())

    yield

    for writer in writers:
        thread = timer_threads.get(writer)
        if thread is not None and thread.is_alive():
            writer.stop()
    leaked = [t for t in threading.enumerate() if t.name == TIMER_THREAD_NAME and t not in before]
    for thread in leaked:
        join_thread(thread, JOIN_TIMEOUT_S)
    still_alive = [t.name for t in leaked if t.is_alive()]
    assert not still_alive, f"WAL timer thread outlived its test: {still_alive}"
