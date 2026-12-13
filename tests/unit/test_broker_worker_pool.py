"""The persistent broker call pool (order/broker_worker.py).

The adapter used to start one thread per broker call. These tests pin what the pool must keep
(a stuck SDK call never blocks another call, every admitted call ends with an outcome) and the bounds
it adds (per-lane caps, fail-closed refusals, orderly close, replacement of a lost worker). Threads are
held by ``threading.Event`` gates, never by sleeps; the only waits are bounded polls of a pool counter.
"""

from __future__ import annotations

import gc
import threading
import time
from typing import Any, Callable

import pytest

from hft_platform.order import broker_worker as broker_worker_mod
from hft_platform.order.broker_worker import (
    BrokerCallPool,
    BrokerPoolClosed,
    BrokerPoolRefused,
    BrokerPoolSaturated,
    BrokerPoolUnavailable,
    BrokerWorkerDied,
    CloseReport,
)


class _Fatal(BaseException):
    """Escapes every ``except Exception``, like the failures a worker must not survive."""


class _Gate:
    """A call that signals it started, then holds its worker until released."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def run(self) -> None:
        self.started.set()
        self.release.wait(10.0)


class _Outcomes:
    """Collects what ``reject`` delivers, from whichever thread delivers it."""

    def __init__(self) -> None:
        self.items: list[BaseException] = []
        self.delivered = threading.Event()

    def reject(self, exc: BaseException) -> None:
        self.items.append(exc)
        self.delivered.set()


class _InertThreading:
    """Thread starts succeed but nothing ever runs: admitted calls stay queued."""

    class Thread:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            return None

    def __getattr__(self, name: str) -> Any:
        return getattr(threading, name)


class _ThreadlessThreading:
    """The platform refuses to start a thread."""

    class Thread:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    def __getattr__(self, name: str) -> Any:
        return getattr(threading, name)


def _ignore(exc: BaseException) -> None:
    return None


def _wait_until(predicate: Callable[[], bool], timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.001)
    return predicate()


def _live_threads(prefix: str) -> int:
    return sum(1 for t in threading.enumerate() if t.name.startswith(prefix))


def test_sequential_calls_reuse_the_same_worker_thread():
    pool = BrokerCallPool(name="bw-reuse", core_workers=1)
    idents: list[int] = []
    for _ in range(25):
        done = threading.Event()

        def run(done: threading.Event = done) -> None:
            idents.append(threading.get_ident())
            done.set()

        pool.submit(run, _ignore)
        assert done.wait(5.0)
        assert _wait_until(lambda: pool.stats().inflight_new == 0)

    assert len(set(idents)) == 1
    assert threading.get_ident() not in idents
    assert pool.stats().threads == 1
    assert pool.stats().submitted == 25


def test_a_stuck_call_does_not_block_a_later_call():
    pool = BrokerCallPool(name="bw-stuck", core_workers=1, max_new=4)
    stuck = _Gate()
    later = threading.Event()
    try:
        pool.submit(stuck.run, _ignore)
        assert stuck.started.wait(5.0)

        pool.submit(later.set, _ignore)

        assert later.wait(5.0)
        assert pool.stats().threads == 2
        assert pool.stats().inflight_new == 1
    finally:
        stuck.release.set()


def test_new_lane_refuses_past_its_cap_and_never_runs_the_refused_call():
    pool = BrokerCallPool(name="bw-newcap", core_workers=1, max_new=2, max_safety=2)
    gates = [_Gate(), _Gate()]
    ran = threading.Event()
    try:
        for gate in gates:
            pool.submit(gate.run, _ignore)
            assert gate.started.wait(5.0)

        with pytest.raises(BrokerPoolSaturated) as refused:
            pool.submit(ran.set, _ignore)

        assert refused.value.reason == "broker_worker_saturated"
        assert isinstance(refused.value, BrokerPoolRefused)
        assert not ran.is_set()
        assert pool.stats().refused_saturated == 1
        assert pool.stats().inflight_new == 2
    finally:
        for gate in gates:
            gate.release.set()


def test_safety_lane_still_runs_when_the_new_lane_is_saturated():
    pool = BrokerCallPool(name="bw-safety", core_workers=1, max_new=1, max_safety=2)
    stuck = _Gate()
    cancel = threading.Event()
    try:
        pool.submit(stuck.run, _ignore)
        assert stuck.started.wait(5.0)
        with pytest.raises(BrokerPoolSaturated):
            pool.submit(lambda: None, _ignore)

        pool.submit(cancel.set, _ignore, safety=True)

        assert cancel.wait(5.0)
        assert pool.stats().refused_saturated == 1
    finally:
        stuck.release.set()


def test_safety_lane_refuses_past_its_own_cap_while_the_new_lane_is_unaffected():
    pool = BrokerCallPool(name="bw-safetycap", core_workers=1, max_new=2, max_safety=1)
    stuck = _Gate()
    new_call = threading.Event()
    try:
        pool.submit(stuck.run, _ignore, safety=True)
        assert stuck.started.wait(5.0)

        with pytest.raises(BrokerPoolSaturated):
            pool.submit(lambda: None, _ignore, safety=True)
        pool.submit(new_call.set, _ignore)

        assert new_call.wait(5.0)
        assert pool.stats().inflight_safety == 1
    finally:
        stuck.release.set()


def test_thread_start_failure_refuses_the_call_before_admitting_it(monkeypatch):
    pool = BrokerCallPool(name="bw-nothread", core_workers=1)
    ran = threading.Event()
    monkeypatch.setattr(broker_worker_mod, "threading", _ThreadlessThreading())

    with pytest.raises(BrokerPoolUnavailable, match="can't start new thread") as refused:
        pool.submit(ran.set, _ignore)

    assert isinstance(refused.value, RuntimeError)
    assert refused.value.reason == "broker_worker_unavailable"
    assert not ran.is_set()
    stats = pool.stats()
    assert (stats.inflight_new, stats.threads, stats.refused_unavailable) == (0, 0, 1)


def test_pool_recovers_once_a_thread_can_be_started_again(monkeypatch):
    pool = BrokerCallPool(name="bw-recover", core_workers=1)
    with monkeypatch.context() as patched:
        patched.setattr(broker_worker_mod, "threading", _ThreadlessThreading())
        with pytest.raises(BrokerPoolUnavailable):
            pool.submit(lambda: None, _ignore)
    done = threading.Event()

    pool.submit(done.set, _ignore)

    assert done.wait(5.0)
    assert pool.stats().refused_unavailable == 1


def test_a_lost_worker_delivers_an_outcome_is_counted_and_is_replaced():
    pool = BrokerCallPool(name="bw-death", core_workers=1)
    outcomes = _Outcomes()

    def fatal() -> None:
        raise _Fatal("worker lost")

    pool.submit(fatal, outcomes.reject)

    assert outcomes.delivered.wait(5.0)
    assert isinstance(outcomes.items[0], BrokerWorkerDied)
    assert "worker lost" in str(outcomes.items[0])
    assert _wait_until(lambda: pool.stats().threads == 0)
    assert pool.stats().worker_deaths == 1
    assert _wait_until(lambda: pool.stats().inflight_new == 0)
    done = threading.Event()

    pool.submit(done.set, _ignore)

    assert done.wait(5.0)
    assert pool.stats().threads == 1


def test_close_rejects_calls_that_never_started_and_refuses_new_ones(monkeypatch):
    pool = BrokerCallPool(name="bw-closeq", core_workers=1)
    monkeypatch.setattr(broker_worker_mod, "threading", _InertThreading())
    ran: list[int] = []
    outcomes = [_Outcomes(), _Outcomes(), _Outcomes()]
    pool.submit(lambda: ran.append(1), outcomes[0].reject)
    pool.submit(lambda: ran.append(2), outcomes[1].reject)
    pool.submit(lambda: ran.append(3), outcomes[2].reject, safety=True)

    report = pool.close(timeout_ns=0)

    assert report == CloseReport(rejected=3, still_running=0)
    assert ran == []
    assert all(isinstance(o.items[0], BrokerPoolClosed) for o in outcomes)
    assert all(len(o.items) == 1 for o in outcomes)
    stats = pool.stats()
    assert (stats.inflight_new, stats.inflight_safety, stats.rejected_on_close) == (0, 0, 3)
    with pytest.raises(BrokerPoolClosed):
        pool.submit(lambda: None, _ignore)
    assert pool.stats().refused_closed == 1
    assert pool.closed is True


def test_close_waits_for_a_running_call_within_the_deadline():
    pool = BrokerCallPool(name="bw-drain", core_workers=1)
    gate = _Gate()
    reports: list[CloseReport] = []
    pool.submit(gate.run, _ignore)
    assert gate.started.wait(5.0)
    closer = threading.Thread(target=lambda: reports.append(pool.close(timeout_ns=10_000_000_000)), daemon=True)
    closer.start()
    try:
        assert _wait_until(lambda: pool.closed)
        assert reports == []

        gate.release.set()
        closer.join(5.0)

        assert not closer.is_alive()
        assert reports == [CloseReport(rejected=0, still_running=0)]
    finally:
        gate.release.set()


def test_close_reports_a_call_still_running_after_the_deadline_and_workers_then_stop():
    pool = BrokerCallPool(name="bw-late", core_workers=1)
    gate = _Gate()
    pool.submit(gate.run, _ignore)
    assert gate.started.wait(5.0)

    report = pool.close(timeout_ns=10_000_000)

    assert report == CloseReport(rejected=0, still_running=1)
    gate.release.set()
    assert _wait_until(lambda: _live_threads("bw-late") == 0)
    assert pool.stats().inflight_new == 0


def test_a_failing_reject_callback_does_not_stop_close_from_rejecting_the_rest(monkeypatch):
    pool = BrokerCallPool(name="bw-badreject", core_workers=1)
    monkeypatch.setattr(broker_worker_mod, "threading", _InertThreading())
    second = _Outcomes()

    def failing(exc: BaseException) -> None:
        raise RuntimeError("loop is closed")

    pool.submit(lambda: None, failing)
    pool.submit(lambda: None, second.reject)

    report = pool.close(timeout_ns=0)

    assert report.rejected == 2
    assert isinstance(second.items[0], BrokerPoolClosed)
    assert pool.stats().inflight_new == 0


def test_worker_threads_stop_when_the_pool_is_garbage_collected():
    pool = BrokerCallPool(name="bw-gcprobe", core_workers=1)
    done = threading.Event()
    pool.submit(done.set, _ignore)
    assert done.wait(5.0)
    assert _live_threads("bw-gcprobe") == 1

    del pool
    gc.collect()

    assert _wait_until(lambda: _live_threads("bw-gcprobe") == 0)


def test_extra_threads_retire_down_to_the_core_size_when_idle():
    pool = BrokerCallPool(name="bw-retire", core_workers=1, max_new=4, idle_exit_ns=20_000_000)
    gates = [_Gate(), _Gate(), _Gate()]
    for gate in gates:
        pool.submit(gate.run, _ignore)
        assert gate.started.wait(5.0)
    assert pool.stats().threads == 3

    for gate in gates:
        gate.release.set()

    assert _wait_until(lambda: pool.stats().threads == 1)
    assert pool.stats().inflight_new == 0


def test_prestart_starts_the_core_threads_once():
    pool = BrokerCallPool(name="bw-prestart", core_workers=2)

    first = pool.prestart()
    second = pool.prestart()

    assert (first, second) == (2, 0)
    assert pool.stats().threads == 2
    assert _live_threads("bw-prestart") == 2


def test_prestart_on_a_closed_pool_is_refused():
    pool = BrokerCallPool(name="bw-prestartclosed", core_workers=1)
    pool.close(timeout_ns=0)

    with pytest.raises(BrokerPoolClosed):
        pool.prestart()

    assert pool.closed is True


@pytest.mark.parametrize(
    "kwargs",
    [{"core_workers": 0}, {"max_new": 0}, {"max_safety": 0}, {"idle_exit_ns": 0}],
)
def test_invalid_pool_sizes_are_rejected_at_construction(kwargs):
    with pytest.raises(ValueError):
        BrokerCallPool(name="bw-invalid", **kwargs)

    assert _live_threads("bw-invalid") == 0


def test_many_threads_submitting_concurrently_all_complete_and_counters_return_to_zero():
    pool = BrokerCallPool(name="bw-stress", core_workers=2, max_new=64, max_safety=64)
    per_thread = 150
    submitters = 8
    completed = []
    refused = []
    lock = threading.Lock()

    def submit_many(index: int) -> None:
        for i in range(per_thread):
            done = threading.Event()

            def run(done: threading.Event = done) -> None:
                with lock:
                    completed.append(1)
                done.set()

            try:
                pool.submit(run, _ignore, safety=bool(i % 3 == 0))
            except BrokerPoolSaturated:
                with lock:
                    refused.append(1)
                continue
            assert done.wait(5.0)

    threads = [threading.Thread(target=submit_many, args=(n,), daemon=True) for n in range(submitters)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30.0)

    assert not any(t.is_alive() for t in threads)
    assert len(completed) + len(refused) == per_thread * submitters
    assert _wait_until(lambda: pool.stats().inflight_new == 0 and pool.stats().inflight_safety == 0)
    assert pool.stats().submitted == len(completed)
    assert pool.stats().threads <= 128
