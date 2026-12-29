"""Measure how long the in-process detector takes to see each injected critical fault.

Each sample changes the signal the production probe reads, at a random phase of
the detector's cycle, and waits for the detection. Both ends of the interval are
read from CLOCK_MONOTONIC_RAW. The detector decides on CLOCK_MONOTONIC, so it
cannot influence its own measurement. The run also compares the number of
injections with ``critical_fault_detected_total``.

Real signals: asyncio tasks, OS threads, a StormGuard, the trace writer and the
WAL counters. The feed, session and journal signals are plain attributes with
the names the platform uses. Broker, network and disk delays before a signal
changes are outside this measurement. Scrape, alert rule and notification delays
after the detection are outside it too.

A thread is stopped only after a check has seen it alive. The detector never reports
one that dies before its first check, and this benchmark does not show that.

``feed_silence`` is timed from the moment the silence threshold is crossed.
``event_loop_gil_held`` blocks the GIL itself, which stops every Python thread.
It is reported and must be detected, but it has no 100 ms bound: the detector
cannot run before the GIL is released. With ``--watcher`` the same injections are
also timed as the watcher process sees them, from the onset until its evidence
line has been written. That row, ``gil_held_seen_outside``, has the 100 ms bound.
Stalls the watcher reports without an injection are counted as well.

Run it on an idle machine. Exit status 1 means a missed fault, a counter that
does not equal the number of injections, a detection of a fault that was not
injected, a detection timed before its own fault, or a bounded fault with a P99
above 100 ms.
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import logging
import multiprocessing
import os
import random
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import numpy as np
import structlog

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.diagnostics import trace as trace_module
from hft_platform.diagnostics.trace import DecisionTraceSampler
from hft_platform.observability.fault_detector import (
    CHECK_INTERVAL_S,
    FaultDetection,
    build_fault_detector,
)
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.risk.storm_guard import StormGuard

TARGET_MS = 100.0
WAIT_S = 2.0
GIL_HOLD_S = 0.12
GIL_SAMPLE_CAP = 1000
FEED_THRESHOLD_S = 0.05
THREAD_NAME = "ledger-journal-writer"


def raw_ns() -> int:
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)


class _FailingSampler(DecisionTraceSampler):
    """The production writer with storage that can fail on demand."""

    __slots__ = ("bench",)

    def _write_record(self, **kwargs: Any) -> None:
        bench = getattr(self, "bench", None)
        if bench is not None and bench.storage_broken:
            bench.mark_onset()
            raise OSError("synthetic storage failure")
        super()._write_record(**kwargs)


class Bench:
    """A loop thread, the production detector and the signals it reads."""

    def __init__(self, seed: int, directory: str) -> None:
        self.random = random.Random(seed)
        self.metrics = MetricsRegistry.get()
        self.metrics.market_trading_hours_active.set(1)
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(target=self.loop.run_forever, name="bench-loop", daemon=True)
        self.loop_thread.start()
        self.guard = StormGuard()
        self.guard.thresholds.feed_gap_storm_s = FEED_THRESHOLD_S
        self.storage_broken = False
        self.sampler = _FailingSampler(True, 1, directory, 1_000_000_000)
        self.sampler.bench = self
        trace_module._SAMPLER = self.sampler
        trace_module.WRITER_ERROR_BACKOFF_S = 0.01
        self.writer = SimpleNamespace(failed=None)
        self.system = SimpleNamespace(
            running=True,
            tasks={},
            order_mode="sim",
            md_client=SimpleNamespace(logged_in=True),
            order_client=SimpleNamespace(logged_in=True),
            order_adapter=SimpleNamespace(consecutive_session_errors=0),
            storm_guard=self.guard,
            md_service=SimpleNamespace(last_event_mono=float("inf")),
            recorder=SimpleNamespace(),
            risk_engine=SimpleNamespace(
                admission=SimpleNamespace(durable_journal=SimpleNamespace(_writer=self.writer))
            ),
            hotpath_assembly=None,
            _iter_supervised_services=lambda: [("strat", "StrategyRunner", None)],
        )
        self.expected = ""
        self.onset_ns = 0
        self.detected_ns = 0
        self.unexpected = 0
        self.outside: list[int] = []
        self.outside_missed = 0
        self.caught = threading.Event()
        self.task_release: asyncio.Event | None = None
        self.thread_release = threading.Event()
        self.thread: threading.Thread | None = None
        detector = build_fault_detector(self.system, self.loop, self._on_fault)
        if detector is None:
            raise RuntimeError("the detector is disabled in this environment")
        self.detector = detector

    def mark_onset(self) -> None:
        if not self.onset_ns:
            self.onset_ns = raw_ns()

    def _on_fault(self, detection: FaultDetection) -> None:
        now = raw_ns()
        if detection.fault == self.expected and self.onset_ns and not self.caught.is_set():
            self.detected_ns = now
            self.caught.set()
        else:
            self.unexpected += 1

    def on_loop(self, callback: Callable[[], None]) -> None:
        self.loop.call_soon_threadsafe(callback)

    def close(self) -> None:
        self.detector.stop()
        self.storage_broken = False
        self.sampler.close(timeout=30)
        self.on_loop(self.loop.stop)
        self.loop_thread.join(timeout=5)


def _wait_caught(bench: Bench) -> bool:
    """Wait up to ``WAIT_S``; a single timed wait can end early when the wall clock is stepped forward."""
    deadline = time.monotonic() + WAIT_S
    while not bench.caught.wait(max(0.0, deadline - time.monotonic())):
        if time.monotonic() >= deadline:
            return False
    return True


def _stall_sleep(bench: Bench) -> None:
    def block() -> None:
        bench.mark_onset()
        _wait_caught(bench)

    bench.on_loop(block)


def _stall_spin(bench: Bench) -> None:
    def spin() -> None:
        bench.mark_onset()
        end = bench.onset_ns + int(WAIT_S * 1e9)
        while not bench.caught.is_set() and raw_ns() < end:
            pass

    bench.on_loop(spin)


def _hold_gil(bench: Bench) -> None:
    usleep = ctypes.PyDLL(None).usleep

    def hold() -> None:
        bench.mark_onset()
        usleep(int(GIL_HOLD_S * 1e6))

    bench.on_loop(hold)


def _prepare_task(bench: Bench) -> None:
    ready = threading.Event()

    async def service(release: asyncio.Event) -> None:
        await release.wait()
        bench.mark_onset()
        raise RuntimeError("synthetic crash")

    def start() -> None:
        bench.task_release = asyncio.Event()
        bench.system.tasks["strat"] = bench.loop.create_task(service(bench.task_release))
        ready.set()

    bench.on_loop(start)
    ready.wait(WAIT_S)


def _kill_task(bench: Bench) -> None:
    if bench.task_release is not None:
        bench.on_loop(bench.task_release.set)


def _prepare_thread(bench: Bench) -> None:
    bench.thread_release = threading.Event()

    def work(release: threading.Event) -> None:
        release.wait()
        bench.mark_onset()

    bench.thread = threading.Thread(target=work, args=(bench.thread_release,), name=THREAD_NAME, daemon=True)
    bench.thread.start()


def _kill_thread(bench: Bench) -> None:
    bench.thread_release.set()


def _halt(bench: Bench) -> None:
    bench.mark_onset()
    bench.guard.trigger_halt("synthetic-benchmark")


def _unhalt(bench: Bench) -> None:
    with bench.guard._state_lock:
        bench.guard._transition(StormGuardState.NORMAL, "synthetic-benchmark")
    bench.guard._emit_pending_transition()


def _silence_feed(bench: Bench) -> None:
    bench.system.md_service.last_event_mono = time.monotonic()
    bench.onset_ns = raw_ns() + int(FEED_THRESHOLD_S * 1e9)


def _resume_feed(bench: Bench) -> None:
    bench.system.md_service.last_event_mono = float("inf")


def _log_out(bench: Bench) -> None:
    bench.mark_onset()
    bench.system.md_client.logged_in = False


def _log_in(bench: Bench) -> None:
    bench.system.md_client.logged_in = True


def _fail_journal(bench: Bench) -> None:
    bench.mark_onset()
    bench.writer.failed = "fsync_error"


def _repair_journal(bench: Bench) -> None:
    bench.writer.failed = None


def _fail_fallback(bench: Bench) -> None:
    bench.mark_onset()
    bench.metrics.recorder_exec_wal_fallback_failure_total.labels(topic="fills").inc()


def _break_storage(bench: Bench) -> None:
    bench.storage_broken = True
    bench.sampler.emit_always(stage="fill", trace_id="benchmark", payload={})


def _repair_storage(bench: Bench) -> None:
    bench.storage_broken = False
    deadline = time.monotonic() + WAIT_S
    while bench.sampler.write_failing and time.monotonic() < deadline:
        time.sleep(0.001)


def _nothing(bench: Bench) -> None:
    return None


@dataclass(frozen=True, slots=True)
class Injection:
    fault: str
    inject: Callable[[Bench], None]
    prepare: Callable[[Bench], None] = _nothing
    clear: Callable[[Bench], None] = _nothing
    bounded: bool = True


INJECTIONS: dict[str, Injection] = {
    "event_loop_blocked": Injection("event_loop_stall", _stall_sleep),
    "event_loop_spinning": Injection("event_loop_stall", _stall_spin),
    "event_loop_gil_held": Injection("event_loop_stall", _hold_gil, bounded=False),
    "critical_task_dead": Injection("critical_task_dead", _kill_task, _prepare_task, _prepare_task),
    "critical_thread_dead": Injection("critical_thread_dead", _kill_thread, _prepare_thread, _prepare_thread),
    "stormguard_halt": Injection("stormguard_halt", _halt, clear=_unhalt),
    "feed_silence": Injection("feed_silence", _silence_feed, clear=_resume_feed),
    "broker_session_loss": Injection("broker_session_loss", _log_out, clear=_log_in),
    "journal_failure": Injection("journal_failure", _fail_journal, clear=_repair_journal),
    "wal_fallback_failure": Injection("wal_fallback_failure", _fail_fallback),
    "trace_writer_failure": Injection("trace_writer_failure", _break_storage, clear=_repair_storage),
}


def _wait_cleared(bench: Bench, fault: str) -> None:
    deadline = time.monotonic() + WAIT_S
    while bench.detector.active(fault) and time.monotonic() < deadline:
        time.sleep(0.001)


def _wait_checked(bench: Bench, fault: str) -> None:
    """Wait for one whole check, which has then seen the healthy state: only a thread seen alive is missed later."""
    since = time.monotonic()
    while bench.detector._last_ok[fault] < since and time.monotonic() < since + WAIT_S:
        time.sleep(0.001)


def _time_outside(bench: Bench, stalls_before: int) -> None:
    """Read when the watcher had reported the stall that just ended; it must be exactly one report."""
    watcher = bench.detector.watcher
    if watcher.stalls == stalls_before + 1:
        bench.outside.append(watcher.reported_at_ns - bench.onset_ns)
    else:
        bench.outside_missed += 1


def _measure(bench: Bench, injection: Injection, samples: int) -> tuple[list[int], int, int]:
    counter = bench.metrics.critical_fault_detected_total.labels(fault=injection.fault)
    counted_before = counter._value.get()
    delays: list[int] = []
    missed = 0
    bench.expected = injection.fault
    watched = bench.detector.watcher is not None and injection.inject is _hold_gil
    injection.prepare(bench)
    for _ in range(samples):
        _wait_checked(bench, injection.fault)
        time.sleep(CHECK_INTERVAL_S * (1 + bench.random.random()))
        bench.onset_ns = 0
        bench.caught.clear()
        stalls = bench.detector.watcher.stalls if watched else 0
        injection.inject(bench)
        if _wait_caught(bench):
            delays.append(bench.detected_ns - bench.onset_ns)
            if watched:
                _time_outside(bench, stalls)
        else:
            missed += 1
        injection.clear(bench)
        _wait_cleared(bench, injection.fault)
    return delays, missed, int(counter._value.get() - counted_before)


def _order(seed: int) -> list[tuple[str, Injection]]:
    """Start each worker at another fault, so that the workers do not all spin at the same time."""
    faults = list(INJECTIONS.items())
    first = seed % len(faults)
    return faults[first:] + faults[:first]


def _quiet_logs() -> None:
    """Keep the cost of formatting a log line and send the output nowhere."""
    sink = open(os.devnull, "w", encoding="utf-8")
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING),
        logger_factory=structlog.PrintLoggerFactory(file=sink),
    )


def run_worker(samples: int, seed: int, watcher: bool = False) -> dict[str, Any]:
    os.environ["HFT_FAULT_DETECT_ENABLED"] = "1"
    os.environ["HFT_FAULT_WATCHER_ENABLED"] = str(int(watcher))
    with tempfile.TemporaryDirectory(prefix="unit01-fault-") as directory:
        os.environ["HFT_FAULT_EVIDENCE_DIR"] = os.path.join(directory, "evidence")
        previous = trace_module._SAMPLER, trace_module.WRITER_ERROR_BACKOFF_S
        bench = Bench(seed, directory)
        bench.detector.start()
        deadline = time.monotonic() + 10.0
        while watcher and not bench.detector.watcher.ready and time.monotonic() < deadline:
            time.sleep(0.01)
        stalls = 0
        try:
            results = {
                name: _measure(bench, injection, samples if injection.bounded or watcher else min(samples, GIL_SAMPLE_CAP))
                for name, injection in _order(seed)
            }
            stalls = bench.detector.watcher.stalls if watcher else 0
        finally:
            bench.close()
            trace_module._SAMPLER, trace_module.WRITER_ERROR_BACKOFF_S = previous
    if watcher:
        results["gil_held_seen_outside"] = (bench.outside, bench.outside_missed, len(bench.outside))
    extra = stalls - len(bench.outside)
    return {"results": results, "unexpected": bench.unexpected, "watcher_unexpected": extra}


def _summary(name: str, parts: list[tuple[list[int], int, int]]) -> dict[str, Any]:
    delays = np.concatenate([np.asarray(part[0], dtype=np.int64) for part in parts]) / 1e6
    missed = sum(part[1] for part in parts)
    row: dict[str, Any] = {
        "samples": int(delays.size) + missed,
        "missed": missed,
        "early": int((delays < 0).sum()),
        "counted": sum(part[2] for part in parts),
        "bounded": name not in INJECTIONS or INJECTIONS[name].bounded,
    }
    if delays.size:
        p50, p99, p999, p9999 = np.percentile(delays, [50, 99, 99.9, 99.99])
        row |= {"p50_ms": p50, "p99_ms": p99, "p99_9_ms": p999, "p99_99_ms": p9999}
        row |= {"max_ms": delays.max(), "min_ms": delays.min(), "over_target": int((delays > TARGET_MS).sum())}
    return {key: round(float(value), 3) if key.endswith("_ms") else value for key, value in row.items()}


def run(samples: int, workers: int, seed: int, watcher: bool = False) -> dict[str, Any]:
    """Run ``samples`` injections of every fault, split over ``workers`` separate processes."""
    started = time.monotonic()
    shares = [samples // workers + (n < samples % workers) for n in range(workers)]
    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload([__name__ if __name__ != "__main__" else "__main__"])
    with ProcessPoolExecutor(max_workers=workers, mp_context=context, initializer=_quiet_logs) as pool:
        parts = list(pool.map(run_worker, shares, range(seed, seed + workers), [watcher] * workers))
    faults = {name: _summary(name, [part["results"][name] for part in parts]) for name in parts[0]["results"]}
    pooled = [np.asarray(p["results"][n][0]) for p in parts for n in INJECTIONS if INJECTIONS[n].bounded]
    merged = np.concatenate(pooled) / 1e6
    return {
        "faults": faults,
        "missed": sum(row["missed"] for row in faults.values()),
        "bounded_samples": int(merged.size),
        "bounded_p99_ms": round(float(np.percentile(merged, 99)), 3) if merged.size else None,
        "unexpected_detections": sum(part["unexpected"] for part in parts),
        "watcher_unexpected_stalls": sum(part["watcher_unexpected"] for part in parts),
        "target_ms": TARGET_MS,
        "workers": workers,
        "load_average_1m": os.getloadavg()[0],
        "elapsed_s": round(time.monotonic() - started, 1),
    }


def problems(report: dict[str, Any]) -> list[str]:
    found = []
    for name, row in report["faults"].items():
        if row["missed"]:
            found.append(f"{name}: {row['missed']} missed")
        if row["counted"] != row["samples"]:
            found.append(f"{name}: counter shows {row['counted']} of {row['samples']}")
        if row.get("early"):
            found.append(f"{name}: {row['early']} detections timed before their fault")
        if row["bounded"] and row.get("p99_ms", float("inf")) > TARGET_MS:
            found.append(f"{name}: P99 {row.get('p99_ms')} ms is above {TARGET_MS} ms")
    if report.get("unexpected_detections"):
        found.append(f"{report['unexpected_detections']} detections of faults that were not injected")
    return found


def _positive(value: str) -> int:
    number = int(value)
    if not 1 <= number <= 1_000_000:
        raise argparse.ArgumentTypeError("expected 1 to 1000000")
    return number


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--samples", type=_positive, default=20, help="injections per fault, up to 1000000")
    parser.add_argument(
        "--workers", type=_positive, default=1, help="independent processes; use at most half the cores"
    )
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--watcher", action="store_true", help="also run and time the watcher process")
    args = parser.parse_args()
    report = run(args.samples, min(args.workers, args.samples), args.seed, args.watcher)
    report["problems"] = problems(report)
    sys.stdout.write(json.dumps(report, sort_keys=True, indent=1) + "\n")
    return int(bool(report["problems"]))


if __name__ == "__main__":
    raise SystemExit(main())
