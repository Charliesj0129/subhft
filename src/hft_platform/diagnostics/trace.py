from __future__ import annotations

import asyncio
import atexit
import fcntl
import json
import os
import threading
import time
from collections import deque
from contextlib import suppress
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
WRITER_ERROR_BACKOFF_S = 1.0
DEFAULT_CRITICAL_CAPACITY = 65_536
GAP_STAGE = "trace_gap"
OPEN_MARKER_PREFIX = ".trace-open-"
_LOSS_LOG_EVERY = 1000
logger = get_logger(__name__)
_INTENT_TRACE_SEQUENCE = count()
CRITICAL_TRACE_STAGES = frozenset(
    (
        "order_intent",
        "risk_decision",
        "order_command",
        "order_status",
        "order_dead_letter",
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
        "order_enqueue_api_preempt",
        "order_dispatch_start",
        "order_dispatch_ok",
        "order_dispatch_error",
        "order_reject",
        "execution_fill",
        "execution_fill_recovered",
        "execution_applied",
        "critical_fault",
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
    """Bounded handoff to one JSON/file worker, with a separate lane for critical records.

    Critical records (``CRITICAL_TRACE_STAGES`` and everything sent through
    ``emit_always``) are appended to a deque. An append is atomic under the GIL,
    so producers on any thread take no lock and cannot lose a record to each
    other or to a flood of ordinary events. The worker writes this lane first.
    A critical record is lost only when its lane is full, when it arrives after
    close, or when storage still fails during the final drain. Every such loss
    is counted in ``trace_critical_records_lost_total``, logged, and written to
    the trace itself as a ``trace_gap`` record.

    A storage error keeps the record and retries it after a wait, so an outage
    shorter than the lane's capacity loses nothing. Each record is one
    unbuffered write, so a process crash loses only what the worker had not yet
    written. That amount cannot be counted from a dead process; the open marker
    it leaves behind makes the next start report it. A power failure can also
    lose written records, because nothing is synced to the device.

    Ordinary records use a drop-newest ring. Producers transfer ownership of a fresh payload containing scalar values.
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
    critical_capacity: int = DEFAULT_CRITICAL_CAPACITY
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
    _ring_accepted: int = field(default=0, init=False)
    _critical: deque[tuple[int, str, str, dict[str, Any]]] = field(default_factory=deque, init=False, repr=False)
    _critical_accepted: dict[int, int] = field(default_factory=dict, init=False, repr=False)
    _critical_full: dict[int, int] = field(default_factory=dict, init=False, repr=False)
    _critical_closed: dict[int, int] = field(default_factory=dict, init=False, repr=False)
    _critical_write_lost: int = field(default=0, init=False)
    _payloads_lost: int = field(default=0, init=False)
    _held: tuple[int, str, str, dict[str, Any] | None] | None = field(default=None, init=False, repr=False)
    _retry_at: float = field(default=0.0, init=False, repr=False)
    _write_started: float = field(default=0.0, init=False, repr=False)
    _unreported_gap: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _marker: Any = field(default=None, init=False, repr=False)
    _marker_path: Path | None = field(default=None, init=False, repr=False)
    metrics: Any = field(default=None, init=False, repr=False)
    _reported_critical_full: int = field(default=0, init=False, repr=False)
    write_failing: bool = field(default=False, init=False)
    write_retries_total: int = field(default=0, init=False)
    completed_total: int = field(default=0, init=False)
    written_total: int = field(default=0, init=False)
    write_errors_total: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self.sample_every = max(1, self.sample_every)
        self.buffer_capacity = max(1, self.buffer_capacity)
        self.critical_capacity = max(1, self.critical_capacity)
        if not self.enabled:
            return
        self._slots = [_TraceSlot() for _ in range(self.buffer_capacity)]
        metrics = self.metrics = MetricsRegistry.get()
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
        try:
            critical = max(1, int(os.getenv("HFT_DIAG_TRACE_CRITICAL_CAPACITY", str(DEFAULT_CRITICAL_CAPACITY))))
        except ValueError:
            critical = DEFAULT_CRITICAL_CAPACITY
        return cls(enabled, sample_every, out_dir, max_bytes, buffer_capacity=capacity, critical_capacity=critical)

    def emit(self, *, stage: str, trace_id: str, payload: dict[str, Any]) -> None:
        if not self.enabled:
            return
        if stage in CRITICAL_TRACE_STAGES:
            self._enqueue_critical(stage, trace_id, payload)
            return
        self._counter = (self._counter + 1) % self.sample_every
        if self._counter == 0:
            self._enqueue(stage, trace_id, payload)

    def emit_always(self, *, stage: str, trace_id: str, payload: dict[str, Any]) -> None:
        if self.enabled:
            self._enqueue_critical(stage, trace_id, payload)

    def _enqueue_critical(self, stage: str, trace_id: str, payload: dict[str, Any]) -> None:
        """Append without a lock. Each thread counts in its own key, so no increment is overwritten."""
        thread_id = threading.get_ident()
        if self._closed:
            self._critical_closed[thread_id] = self._critical_closed.get(thread_id, 0) + 1
            self._report_closed_loss(stage, trace_id)
            return
        if len(self._critical) >= self.critical_capacity:
            self._critical_full[thread_id] = self._critical_full.get(thread_id, 0) + 1
            return
        self._critical_accepted[thread_id] = self._critical_accepted.get(thread_id, 0) + 1
        self._critical.append((timebase.now_ns(), stage, trace_id, payload))
        if self._closed:
            self._count_stranded()

    def _count_stranded(self) -> None:
        """Count records that were appended while close finished; nobody will write them once the worker is gone."""
        if self._worker is not None and self._worker.is_alive():
            return
        thread_id = threading.get_ident()
        while self._critical:
            try:
                _, stage, trace_id, _ = self._critical.popleft()
            except IndexError:
                return
            self._critical_closed[thread_id] = self._critical_closed.get(thread_id, 0) + 1
            self._report_closed_loss(stage, trace_id)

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
            self._ring_accepted += 1
            self._write += 1
        finally:
            self._lock.release()

    def _run_writer(self) -> None:
        """Drain until closed; a failing cycle is counted and logged, then retried after a bounded wait."""
        try:
            self._report_unclean_shutdowns()
        except Exception as exc:
            logger.error("decision_trace_marker_scan_failed", error_type=type(exc).__name__)
        while True:
            try:
                if self._drain_cycle():
                    self._remove_open_marker()
                    return
            except Exception as exc:
                self._count_write_error("decision_trace_writer_cycle_failed", exc)
                self._wake.wait(timeout=WRITER_ERROR_BACKOFF_S)

    def _drain_cycle(self) -> bool:
        """Wait for work, publish drop counters, write every pending record; True once closed and drained."""
        self._wake.wait(timeout=0.01)
        self._wake.clear()
        self._publish_drop_metrics()
        if self.write_failing and not self._closed and time.monotonic() < self._retry_at:
            return False
        while True:
            critical = True
            record: tuple[int, str, str, dict[str, Any] | None] | None
            try:
                record = self._critical.popleft()
            except IndexError:
                critical = False
                record = self._take_ordinary()
            if record is None:
                self._progress.set()
                self._publish_drop_metrics()
                self._write_gap_record()
                return self._closed and self._pending == 0
            if not self._store(record, critical):
                self._progress.set()
                return False

    def _take_ordinary(self) -> tuple[int, str, str, dict[str, Any] | None] | None:
        if self._held is not None:
            record, self._held = self._held, None
            return record
        if self._read == self._write:
            return None
        slot = self._slots[self._read % self.buffer_capacity]
        detached = (slot.ts_ns, slot.stage, slot.trace_id, slot.payload)
        slot.payload = None
        self._read += 1
        return detached

    def _store(self, record: tuple[int, str, str, dict[str, Any] | None], critical: bool) -> bool:
        """Write one record. False means storage failed and the record was kept for a later attempt."""
        ts_ns, stage, trace_id, payload = record
        self._write_started = time.monotonic()
        try:
            try:
                self._write_record(ts_ns=ts_ns, stage=stage, trace_id=trace_id, payload=payload)
            except OSError:
                raise
            except Exception as exc:
                self._write_record(
                    ts_ns=ts_ns, stage=stage, trace_id=trace_id, payload={"payload_error": type(exc).__name__}
                )
                self._payloads_lost += 1
                logger.error(
                    "decision_trace_payload_lost", stage=stage, trace_id=trace_id, error_type=type(exc).__name__
                )
                if critical:
                    self._count_critical_loss("payload")
        except OSError as exc:
            self._count_retry(exc)
            if not self._closed:
                if critical:
                    self._critical.appendleft((ts_ns, stage, trace_id, payload or {}))
                else:
                    self._held = record
                self._retry_at = time.monotonic() + WRITER_ERROR_BACKOFF_S
                return False
            self._lose_record(stage, trace_id, critical, exc)
        except Exception as exc:
            self._lose_record(stage, trace_id, critical, exc)
        else:
            self.written_total += 1
            if self.write_failing:
                self.write_failing = False
                logger.info("decision_trace_writer_recovered", pending=self._pending)
        finally:
            self._write_started = 0.0
        self.completed_total += 1
        if self.completed_total % 64 == 0:
            self._progress.set()
        return True

    def _count_retry(self, exc: OSError) -> None:
        self.write_retries_total += 1
        with metric_write:
            self.metrics.trace_write_retries_total.inc()
        if not self.write_failing:
            self.write_failing = True
            logger.error("decision_trace_write_failed", error_type=type(exc).__name__, pending=self._pending)

    def _lose_record(self, stage: str, trace_id: str, critical: bool, exc: Exception) -> None:
        self.write_errors_total += 1
        if self._error_metric is not None:
            with metric_write:
                self._error_metric.inc()
        if critical:
            self._critical_write_lost += 1
            self._count_critical_loss("write")
        if self.write_errors_total % _LOSS_LOG_EVERY == 1:
            logger.error(
                "decision_trace_record_lost",
                stage=stage,
                trace_id=trace_id,
                error_type=type(exc).__name__,
                lost=self.write_errors_total,
            )

    def _count_critical_loss(self, reason: str, count: int = 1) -> None:
        self._unreported_gap[reason] = self._unreported_gap.get(reason, 0) + count
        with metric_write:
            self.metrics.trace_critical_records_lost_total.labels(reason=reason).inc(count)

    def _report_closed_loss(self, stage: str, trace_id: str) -> None:
        """The worker may be gone, so the producer reports this loss itself. Trading has stopped by then."""
        with metric_write:
            self.metrics.trace_critical_records_lost_total.labels(reason="closed").inc()
        lost = sum(list(self._critical_closed.values()))
        if lost % _LOSS_LOG_EVERY == 1:
            logger.error("decision_trace_record_after_close", stage=stage, trace_id=trace_id, lost=lost)

    def _write_gap_record(self) -> None:
        """Leave critical losses in the trace, so a reader of the file alone can tell that it is incomplete."""
        if not self._unreported_gap:
            return
        try:
            self._write_record(
                ts_ns=timebase.now_ns(), stage=GAP_STAGE, trace_id="", payload={"lost": dict(self._unreported_gap)}
            )
        except Exception as exc:
            logger.debug("decision_trace_gap_write_failed", error_type=type(exc).__name__)
            return
        self._unreported_gap.clear()

    def _report_unclean_shutdowns(self) -> None:
        """Report every open marker whose owner is gone: that process ended before its final drain."""
        for path in sorted(Path(self.out_dir).glob(f"{OPEN_MARKER_PREFIX}*")):
            with suppress(OSError), path.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                path.unlink()
                logger.error("decision_trace_unclean_shutdown", marker=path.name)
                self._unreported_gap["unclean_shutdown"] = self._unreported_gap.get("unclean_shutdown", 0) + 1
                with metric_write:
                    self.metrics.trace_unclean_shutdowns_total.inc()

    def _create_open_marker(self, directory: Path) -> None:
        """Hold a locked file while records may be pending. The kernel drops the lock if the process dies."""
        path = directory / f"{OPEN_MARKER_PREFIX}{os.getpid()}-{time.time_ns()}"
        stream = path.open("wb")
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self._marker, self._marker_path = stream, path

    def _remove_open_marker(self) -> None:
        if self._marker is None or self._marker_path is None:
            return
        with suppress(OSError):
            self._marker_path.unlink()
            self._marker.close()
        self._marker = None

    def _count_write_error(self, event: str, exc: Exception) -> None:
        self.write_errors_total += 1
        if self._error_metric is not None:
            with metric_write:
                self._error_metric.inc()
        logger.error(event, error_type=type(exc).__name__)

    @property
    def accepted_total(self) -> int:
        return self._ring_accepted + sum(list(self._critical_accepted.values()))

    @property
    def critical_lost_total(self) -> int:
        """Critical records that will never be written by this process."""
        refused = sum(list(self._critical_full.values())) + sum(list(self._critical_closed.values()))
        return refused + self._critical_write_lost

    def write_blocked_s(self) -> float:
        """Seconds the write in progress has taken, or 0 when the worker is not writing."""
        started = self._write_started
        return time.monotonic() - started if started else 0.0

    @property
    def dropped_total(self) -> int:
        refused = sum(list(self._critical_full.values())) + sum(list(self._critical_closed.values()))
        return self._full_drops + self._contention_drops + self._closed_drops + refused

    @property
    def _pending(self) -> int:
        return self._write - self._read + len(self._critical) + (self._held is not None)

    def _publish_drop_metrics(self) -> None:
        """Only the worker takes Prometheus locks, including on overflow."""
        critical_full = sum(list(self._critical_full.values()))
        if critical_full > self._reported_critical_full:
            lost = critical_full - self._reported_critical_full
            self._reported_critical_full = critical_full
            self._count_critical_loss("full", lost)
            logger.error("decision_trace_critical_lane_full", lost=lost, capacity=self.critical_capacity)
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
            if self.write_failing:
                return False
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
                logger.error("decision_trace_close_timed_out", pending=self._pending)
                return False
            self._count_stranded()
            return self.completed_total == self.accepted_total and self.write_errors_total == 0
        return self.accepted_total == 0

    def _write_record(self, *, ts_ns: int, stage: str, trace_id: str, payload: dict[str, Any] | None) -> None:
        record = {
            "ts_ns": ts_ns,
            "stage": str(stage),
            "trace_id": str(trace_id or ""),
            "payload": serialize(payload),
        }
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8", "backslashreplace")
        path = self._current_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if self._marker_path is None:
            self._create_open_marker(path.parent)
        if path.exists() and path.stat().st_size >= self.max_bytes_per_file:
            path = self._rollover_path(path)
        with path.open("ab", buffering=0) as stream:
            start = stream.seek(0, os.SEEK_END)
            try:
                if stream.write(line) != len(line):
                    raise OSError("short trace write")
            except OSError:
                with suppress(OSError):
                    stream.truncate(start)
                raise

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


def current_trace_sampler() -> DecisionTraceSampler | None:
    """The enabled sampler already in use, without creating one."""
    return _SAMPLER if _SAMPLER is not None and _SAMPLER.enabled else None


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
