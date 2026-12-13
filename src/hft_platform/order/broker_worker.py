"""Persistent, bounded worker pool for blocking broker SDK calls.

``OrderAdapter`` used to start one new ``threading.Thread`` for every broker
call. On the order path that thread start cost about 100 us of a 213 us P50
window (the time from risk evaluation to the SDK's ``place_order`` being
entered). This module replaces it with threads that already exist and block on
a queue created once, so handing a call to the SDK costs one lock acquisition
and one queue put.

The pool keeps every property the per-call thread had, and adds the bounds a
per-call thread never had:

* **A stuck call never blocks another call.** Admitted calls are counted until
  they finish, a call that timed out on the waiter's side included, and a
  thread is started on demand whenever fewer threads are alive than calls are
  admitted. A queued call therefore always has an idle thread owed to it; it
  never waits behind a call stuck in the SDK.
* **The thread count is bounded, per lane.** ``max_new`` caps admitted calls
  of the NEW lane (place, amend, anything that can add exposure), ``max_safety``
  caps the SAFETY lane (cancel, force-flat). Thread count is at most the sum.
  Past its cap a lane refuses with ``BrokerPoolSaturated`` instead of queueing
  without bound, and the caller reports a refusal with feedback.
* **The SAFETY lane is never starved by the NEW lane.** A NEW call is refused
  once ``max_new`` calls are stuck in the SDK; a cancel still gets a thread.
  HALT blocks new orders; cancels stay allowed.
* **No silent drop.** ``close`` lets running and queued calls finish within a
  deadline, then rejects every call that never started through its ``reject``
  callback, so each waiter receives an outcome. A worker that dies delivers an
  outcome for the call it was running, is counted, and is replaced on demand.
* **Fail closed.** After a worker death, a failed thread start, a full lane or
  a closed pool, ``submit`` raises a ``BrokerPoolRefused`` subclass before the
  call is accepted: the SDK is provably never reached.

Callbacks entering the event loop still go through
``loop.call_soon_threadsafe`` in the callables the adapter supplies; this
module never touches an event loop.

The queue is a ``queue.SimpleQueue`` built once. Its depth is bounded by the
admission counters, not by a ``maxsize``: a lane at its cap refuses, so the
queue never holds more than ``max_new + max_safety`` calls.
"""

from __future__ import annotations

import queue
import threading
import weakref
from typing import Any, Callable, Final, NamedTuple, cast

from hft_platform.utils.logging import get_logger

logger = get_logger("broker_worker")

DEFAULT_CORE_WORKERS: Final = 2
DEFAULT_MAX_NEW: Final = 32
DEFAULT_MAX_SAFETY: Final = 16
NS_PER_S: Final = 1_000_000_000
DEFAULT_IDLE_EXIT_NS: Final = 30 * NS_PER_S
DEFAULT_CLOSE_TIMEOUT_NS: Final = 5 * NS_PER_S

_STOP: Final = object()


class BrokerPoolRefused(RuntimeError):
    """The pool did not accept the call, so the SDK was never reached.

    ``reason`` is the stable label used on ``order_local_reject_total``.
    """

    reason = "broker_worker_refused"


class BrokerPoolSaturated(BrokerPoolRefused):
    """The lane is at its cap: that many calls are admitted and not finished."""

    reason = "broker_worker_saturated"


class BrokerPoolClosed(BrokerPoolRefused):
    """The pool is closed; also the outcome of a queued call rejected on close."""

    reason = "broker_worker_closed"


class BrokerPoolUnavailable(BrokerPoolRefused):
    """No worker thread could be provided (the platform refused to start one)."""

    reason = "broker_worker_unavailable"


class OrderOutcomeUnknownError(RuntimeError):
    """The call may have reached the broker and its outcome is not known.

    The class name is the contract: ``OrderAdapter._is_outcome_unknown`` recognises it by name, the same
    way it recognises the SDK's own error of that name, so a mutating call that ends in one is booked as an
    unknown outcome (phantom candidate, no retry) and not as a plain failure.
    """


class BrokerWorkerDied(OrderOutcomeUnknownError):
    """A worker thread was lost while it held this call; the SDK outcome is unknown."""


class PoolStats(NamedTuple):
    """A consistent snapshot of the pool counters, taken under the pool lock."""

    threads: int
    inflight_new: int
    inflight_safety: int
    submitted: int
    refused_saturated: int
    refused_closed: int
    refused_unavailable: int
    worker_deaths: int
    rejected_on_close: int


class CloseReport(NamedTuple):
    """What ``close`` did: calls rejected unstarted, and calls still running."""

    rejected: int
    still_running: int


class _Call:
    """One admitted call: what to run, how to deliver a refusal, which lane."""

    __slots__ = ("run", "reject", "safety")

    def __init__(self, run: Callable[[], None], reject: Callable[[BaseException], None], safety: bool) -> None:
        self.run = run
        self.reject = reject
        self.safety = safety


class _PoolCore:
    """All pool state. Worker threads reference this object and never the facade.

    Keeping the threads off the facade lets the facade be garbage collected,
    which stops the threads (``weakref.finalize`` in ``BrokerCallPool``).
    """

    def __init__(self, name: str, core_workers: int, max_new: int, max_safety: int, idle_exit_ns: int) -> None:
        self.name = name
        self.core_workers = core_workers
        self.max_new = max_new
        self.max_safety = max_safety
        self.idle_exit_ns = idle_exit_ns
        self.queue: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self.lock = threading.Lock()
        self.drained = threading.Condition(self.lock)
        self.closed = False
        self.threads_alive = 0
        self.inflight_new = 0
        self.inflight_safety = 0
        self.serial = 0
        self.submitted = 0
        self.refused_saturated = 0
        self.refused_closed = 0
        self.refused_unavailable = 0
        self.worker_deaths = 0
        self.rejected_on_close = 0

    def submit(self, run: Callable[[], None], reject: Callable[[BaseException], None], safety: bool) -> None:
        call = _Call(run, reject, safety)
        with self.lock:
            if self.closed:
                self.refused_closed += 1
                raise BrokerPoolClosed(f"{self.name} pool is closed")
            if safety:
                if self.inflight_safety >= self.max_safety:
                    self.refused_saturated += 1
                    raise BrokerPoolSaturated(f"{self.name} safety lane full: {self.inflight_safety} calls admitted")
            elif self.inflight_new >= self.max_new:
                self.refused_saturated += 1
                raise BrokerPoolSaturated(f"{self.name} new-order lane full: {self.inflight_new} calls admitted")
            while self.threads_alive < self.inflight_new + self.inflight_safety + 1:
                self._spawn_locked()
            if safety:
                self.inflight_safety += 1
            else:
                self.inflight_new += 1
            self.submitted += 1
            self.queue.put(call)

    def prestart(self) -> int:
        started = 0
        with self.lock:
            if self.closed:
                raise BrokerPoolClosed(f"{self.name} pool is closed")
            while self.threads_alive < self.core_workers:
                self._spawn_locked()
                started += 1
        return started

    def _spawn_locked(self) -> None:
        self.serial += 1
        try:
            thread = threading.Thread(target=_worker_main, args=(self,), name=f"{self.name}-{self.serial}", daemon=True)
            thread.start()
        except RuntimeError as exc:
            self.refused_unavailable += 1
            raise BrokerPoolUnavailable(f"cannot start a {self.name} worker thread: {exc}") from exc
        self.threads_alive += 1

    def execute(self, call: _Call) -> bool:
        """Run one call; False when it escaped and this worker must end."""
        try:
            call.run()
        except BaseException as exc:
            self._worker_lost(call, exc)
            return False
        finally:
            self.release(call.safety)
        return True

    def _worker_lost(self, call: _Call, exc: BaseException) -> None:
        with self.lock:
            self.worker_deaths += 1
        logger.critical("broker_worker_died", pool=self.name, error=repr(exc), exc_info=True)
        self.deliver_rejection(call, BrokerWorkerDied(f"{self.name} worker lost while running a call: {exc!r}"))

    def deliver_rejection(self, call: _Call, exc: BaseException) -> None:
        try:
            call.reject(exc)
        except Exception:
            logger.error("broker_worker_reject_failed", pool=self.name, exc_info=True)

    def release(self, safety: bool) -> None:
        with self.lock:
            if safety:
                self.inflight_safety -= 1
            else:
                self.inflight_new -= 1
            if self.closed and self.inflight_new + self.inflight_safety == 0:
                self.drained.notify_all()

    def retire_if_spare(self) -> bool:
        """Leave the pool when idle and more threads exist than calls need; decrements the count."""
        with self.lock:
            if self.threads_alive > self.core_workers and self.threads_alive > self.inflight_new + self.inflight_safety:
                self.threads_alive -= 1
                return True
        return False

    def thread_lost(self) -> None:
        with self.lock:
            self.threads_alive -= 1

    def close(self, timeout_ns: int) -> CloseReport:
        with self.drained:
            self.closed = True
            self.drained.wait_for(
                lambda: self.inflight_new + self.inflight_safety == 0, timeout=max(0, timeout_ns) / NS_PER_S
            )
        rejected = self._reject_unstarted(BrokerPoolClosed(f"{self.name} pool closed before the call started"))
        with self.lock:
            still_running = self.inflight_new + self.inflight_safety
            self.rejected_on_close += rejected
            threads = self.threads_alive
        for _ in range(threads):
            self.queue.put(_STOP)
        return CloseReport(rejected=rejected, still_running=still_running)

    def _reject_unstarted(self, exc: BaseException) -> int:
        rejected = 0
        while True:
            try:
                call = self.queue.get_nowait()
            except queue.Empty:
                return rejected
            if call is _STOP:
                continue
            self.deliver_rejection(call, exc)
            self.release(call.safety)
            rejected += 1

    def stop_nowait(self) -> None:
        with self.lock:
            self.closed = True
            threads = self.threads_alive
        for _ in range(threads):
            self.queue.put(_STOP)

    def stats(self) -> PoolStats:
        with self.lock:
            return PoolStats(
                threads=self.threads_alive,
                inflight_new=self.inflight_new,
                inflight_safety=self.inflight_safety,
                submitted=self.submitted,
                refused_saturated=self.refused_saturated,
                refused_closed=self.refused_closed,
                refused_unavailable=self.refused_unavailable,
                worker_deaths=self.worker_deaths,
                rejected_on_close=self.rejected_on_close,
            )


def _worker_main(core: _PoolCore) -> None:
    get = core.queue.get
    idle_s = core.idle_exit_ns / NS_PER_S
    counted = True
    try:
        while True:
            try:
                call = get(timeout=idle_s)
            except queue.Empty:
                if core.retire_if_spare():
                    counted = False
                    return
                continue
            if call is _STOP:
                return
            if not core.execute(call):
                return
    finally:
        if counted:
            core.thread_lost()


class BrokerCallPool:
    """Persistent bounded pool: ``submit`` hands a callable to an already-running thread.

    ``run`` is executed on a worker thread and must deliver its own outcome to
    the waiter (the adapter's closure does, through ``call_soon_threadsafe``).
    ``reject`` is called, from whichever thread rejects, with the exception to
    deliver when ``run`` will never execute or its worker was lost.

    ``core_workers`` is the floor idle threads shrink back to; threads are
    started on first use (or by ``prestart``) and extra ones exit after
    ``idle_exit_ns`` without work.
    """

    __slots__ = ("_core", "_finalizer", "__weakref__")

    def __init__(
        self,
        *,
        name: str = "order-adapter-call",
        core_workers: int = DEFAULT_CORE_WORKERS,
        max_new: int = DEFAULT_MAX_NEW,
        max_safety: int = DEFAULT_MAX_SAFETY,
        idle_exit_ns: int = DEFAULT_IDLE_EXIT_NS,
    ) -> None:
        if core_workers < 1 or max_new < 1 or max_safety < 1:
            raise ValueError("core_workers, max_new and max_safety must each be at least 1")
        if idle_exit_ns <= 0:
            raise ValueError("idle_exit_ns must be positive")
        self._core = _PoolCore(name, core_workers, max_new, max_safety, idle_exit_ns)
        self._finalizer = weakref.finalize(self, self._core.stop_nowait)
        cast(Any, self._finalizer).atexit = False

    def submit(self, run: Callable[[], None], reject: Callable[[BaseException], None], *, safety: bool = False) -> None:
        """Admit a call or raise ``BrokerPoolRefused``; an admitted call is never dropped silently."""
        self._core.submit(run, reject, safety)

    def prestart(self) -> int:
        """Start the core threads now so the first order does not pay for a thread start."""
        return self._core.prestart()

    def close(self, timeout_ns: int = DEFAULT_CLOSE_TIMEOUT_NS) -> CloseReport:
        """Refuse new calls, let admitted ones finish for ``timeout_ns``, reject the rest with an outcome.

        Durations are integer nanoseconds, like every other time value on the order path. Blocks for up to
        ``timeout_ns``: call it off the event loop, or with 0 to reject queued calls at once.
        """
        return self._core.close(timeout_ns)

    def stats(self) -> PoolStats:
        return self._core.stats()

    @property
    def closed(self) -> bool:
        return self._core.closed
