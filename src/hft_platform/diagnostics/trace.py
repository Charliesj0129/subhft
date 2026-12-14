from __future__ import annotations

import asyncio
import atexit
import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from itertools import count
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from structlog import get_logger

from hft_platform.core import timebase
from hft_platform.observability.metric_write import metric_write
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.utils.serialization import serialize

_TZ_TAIPEI = ZoneInfo("Asia/Taipei")
logger = get_logger(__name__)
_INTENT_TRACE_SEQUENCE = count()
CRITICAL_TRACE_STAGES = frozenset(
    (
        "order_intent",
        "risk_decision",
        "order_command",
        "fill",
        "halt_change",
        "strategy_intent_submit",
        "risk_check",
        "risk_approve",
        "risk_reject",
        "risk_command",
        "gateway_dispatch",
        "gateway_reject",
        "gateway_dedup_hit",
        "order_enqueue_api",
        "order_dispatch_start",
        "order_dispatch_ok",
        "order_dispatch_error",
        "order_reject",
        "execution_fill",
        "execution_fill_recovered",
        "execution_applied",
    )
)


def ensure_trace_id(intent: Any) -> str:
    """Assign an identity once for direct/safety intents outside StrategyRunner."""
    trace_id = getattr(intent, "trace_id", "")
    if not trace_id:
        trace_id = f"intent:{timebase.now_ns()}:{next(_INTENT_TRACE_SEQUENCE)}"
        intent.trace_id = trace_id
    return str(trace_id)


@dataclass(slots=True)
class _TraceSlot:
    ts_ns: int = 0
    stage: str = ""
    trace_id: str = ""
    payload: dict[str, Any] | None = None


@dataclass(slots=True)
class DecisionTraceSampler:
    """Drop-newest bounded handoff to one JSON/file worker.

    Producers transfer ownership of a fresh payload containing scalar values.
    They must not mutate it after emit. Slots are allocated once at startup;
    serialization, calendar lookup, rollover and file I/O happen on the worker.
    A busy producer lock also drops rather than delaying order processing.
    CPython's GIL publishes the write cursor only after a slot is initialized;
    the sole reader releases each slot only after detaching its references.
    The worker never acquires the producer lock or delays its critical section.
    flush/close are blocking lifecycle methods, never tick-path operations.
    """

    enabled: bool
    sample_every: int
    out_dir: str
    max_bytes_per_file: int
    buffer_capacity: int = 8192
    _counter: int = 0
    _lock: Any = field(default_factory=threading.Lock, repr=False)
    _slots: list[_TraceSlot] = field(default_factory=list, init=False, repr=False)
    _read: int = field(default=0, init=False)
    _write: int = field(default=0, init=False)
    _closed: bool = field(default=False, init=False)
    _wake: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _progress: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _worker: threading.Thread | None = field(default=None, init=False, repr=False)
    _drop_metric: Any = field(default=None, init=False, repr=False)
    _error_metric: Any = field(default=None, init=False, repr=False)
    _full_drops: int = field(default=0, init=False)
    _contention_drops: int = field(default=0, init=False)
    _closed_drops: int = field(default=0, init=False)
    _reported_drops: list[int] = field(default_factory=lambda: [0, 0, 0], init=False, repr=False)
    accepted_total: int = field(default=0, init=False)
    completed_total: int = field(default=0, init=False)
    written_total: int = field(default=0, init=False)
    write_errors_total: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self.sample_every = max(1, self.sample_every)
        self.buffer_capacity = max(1, self.buffer_capacity)
        if not self.enabled:
            return
        self._slots = [_TraceSlot() for _ in range(self.buffer_capacity)]
        metrics = MetricsRegistry.get()
        self._drop_metric = getattr(metrics, "trace_buffer_dropped_total", None)
        self._error_metric = getattr(metrics, "trace_write_errors_total", None)
        self._worker = threading.Thread(target=self._run_writer, name="decision-trace-writer", daemon=True)
        self._worker.start()

    @classmethod
    def from_env(cls) -> DecisionTraceSampler:
        enabled = str(os.getenv("HFT_DIAG_TRACE_ENABLED", "0")).strip().lower() in {"1", "true", "yes", "on"}
        try:
            sample_every = max(1, int(os.getenv("HFT_DIAG_TRACE_SAMPLE_EVERY", "1")))
        except ValueError:
            sample_every = 100
        out_dir = os.getenv("HFT_DIAG_TRACE_DIR", "outputs/decision_traces")
        try:
            max_bytes = max(1_000_000, int(os.getenv("HFT_DIAG_TRACE_MAX_BYTES", "25000000")))
        except ValueError:
            max_bytes = 25_000_000
        try:
            capacity = max(1, int(os.getenv("HFT_DIAG_TRACE_BUFFER_CAPACITY", "8192")))
        except ValueError:
            capacity = 8192
        return cls(enabled, sample_every, out_dir, max_bytes, buffer_capacity=capacity)

    def emit(self, *, stage: str, trace_id: str, payload: dict[str, Any]) -> None:
        if not self.enabled:
            return
        if stage in CRITICAL_TRACE_STAGES:
            self._enqueue(stage, trace_id, payload)
            return
        self._counter = (self._counter + 1) % self.sample_every
        if self._counter == 0:
            self._enqueue(stage, trace_id, payload)

    def emit_always(self, *, stage: str, trace_id: str, payload: dict[str, Any]) -> None:
        if self.enabled:
            self._enqueue(stage, trace_id, payload)

    def _enqueue(self, stage: str, trace_id: str, payload: dict[str, Any]) -> None:
        if not self._lock.acquire(blocking=False):
            self._contention_drops += 1
            return
        try:
            if self._closed:
                self._closed_drops += 1
                return
            if self._write - self._read == self.buffer_capacity:
                self._full_drops += 1
                return
            slot = self._slots[self._write % self.buffer_capacity]
            slot.ts_ns = timebase.now_ns()
            slot.stage = stage
            slot.trace_id = trace_id
            slot.payload = payload
            self.accepted_total += 1
            self._write += 1
        finally:
            self._lock.release()

    def _run_writer(self) -> None:
        while True:
            self._wake.wait(timeout=0.01)
            self._wake.clear()
            self._publish_drop_metrics()
            while True:
                if self._read == self._write:
                    self._progress.set()
                    self._publish_drop_metrics()
                    if self._closed and self._read == self._write:
                        return
                    break
                slot = self._slots[self._read % self.buffer_capacity]
                ts_ns, stage, trace_id, payload = slot.ts_ns, slot.stage, slot.trace_id, slot.payload
                slot.payload = None
                self._read += 1
                try:
                    self._write_record(ts_ns=ts_ns, stage=stage, trace_id=trace_id, payload=payload)
                    self.written_total += 1
                except Exception as exc:
                    self.write_errors_total += 1
                    if self._error_metric is not None:
                        with metric_write:
                            self._error_metric.inc()
                    logger.error("decision_trace_write_failed", error_type=type(exc).__name__)
                finally:
                    self.completed_total += 1
                    if self.completed_total % 64 == 0:
                        self._progress.set()

    @property
    def dropped_total(self) -> int:
        return self._full_drops + self._contention_drops + self._closed_drops

    @property
    def _pending(self) -> int:
        return self._write - self._read

    def _publish_drop_metrics(self) -> None:
        """Only the worker takes Prometheus locks, including on overflow."""
        for index, (reason, total) in enumerate(
            (("full", self._full_drops), ("contention", self._contention_drops), ("closed", self._closed_drops))
        ):
            delta = total - self._reported_drops[index]
            if delta:
                if self._drop_metric is not None:
                    with metric_write:
                        self._drop_metric.labels(reason=reason).inc(delta)
                self._reported_drops[index] = total

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait for records accepted before this call; report write failure too."""
        target = self.accepted_total
        self._wake.set()
        deadline = time.monotonic() + timeout
        while self.completed_total < target:
            self._progress.clear()
            if self.completed_total >= target:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._progress.wait(timeout=remaining)
        return self.write_errors_total == 0

    def close(self, timeout: float = 5.0) -> bool:
        """Reject new records, drain accepted records, then join the worker."""
        deadline = time.monotonic() + max(0.0, timeout)
        if not self._lock.acquire(timeout=max(0.0, timeout)):
            return False
        try:
            self._closed = True
        finally:
            self._lock.release()
        self._wake.set()
        if self._worker is not None:
            self._worker.join(timeout=max(0.0, deadline - time.monotonic()))
            if self._worker.is_alive():
                return False
            return self.completed_total == self.accepted_total and self.write_errors_total == 0
        return self.accepted_total == 0

    def _write_record(self, *, ts_ns: int, stage: str, trace_id: str, payload: dict[str, Any] | None) -> None:
        record = {
            "ts_ns": ts_ns,
            "stage": str(stage),
            "trace_id": str(trace_id or ""),
            "payload": serialize(payload),
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        path = self._current_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size >= self.max_bytes_per_file:
            path = self._rollover_path(path)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(line)

    def _current_path(self) -> Path:
        day = datetime.now(tz=_TZ_TAIPEI).strftime("%Y%m%d")
        return Path(self.out_dir) / f"{day}.jsonl"

    def _rollover_path(self, base: Path) -> Path:
        for i in range(1, 1000):
            candidate = base.parent / f"{base.stem}.{i:03d}{base.suffix}"
            if not candidate.exists() or candidate.stat().st_size < self.max_bytes_per_file:
                return candidate
        return base.parent / f"{base.stem}.overflow{base.suffix}"


_SAMPLER: DecisionTraceSampler | None = None


def get_trace_sampler() -> DecisionTraceSampler:
    global _SAMPLER
    if _SAMPLER is None or _SAMPLER._closed:
        _SAMPLER = DecisionTraceSampler.from_env()
    return _SAMPLER


def close_trace_sampler(timeout: float = 5.0) -> bool:
    if _SAMPLER is not None:
        return _SAMPLER.close(timeout)
    return True


async def stop_trace_sampler() -> bool:
    """Drain an active writer outside the loop after all producers stop."""
    if _SAMPLER is None or _SAMPLER._worker is None:
        return close_trace_sampler()
    return await asyncio.to_thread(close_trace_sampler)


atexit.register(close_trace_sampler)
