import asyncio
import fcntl
import hashlib
import itertools
import os
import tempfile
import threading
import time
from typing import Any, Callable, Iterable

from structlog import get_logger

from hft_platform.core import timebase
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.utils import jsonfast

logger = get_logger("recorder.wal")

# JSON codec: msgspec.json via hft_platform.utils.jsonfast (no stdlib fallback).
# ``_loads`` is not called here; it stays a module attribute because the WAL
# readers and tests take it from this module.
_dumps = jsonfast.dumps_str
_dumps_bytes = jsonfast.dumps
_loads = jsonfast.loads


_file_seq = itertools.count()

_MARKET_DATA_TABLES = frozenset({"market_data", "hft.market_data"})


def _batch_name(suffix: str) -> str:
    return f"batch_{int(timebase.now_ns())}_{next(_file_seq)}{suffix}"


def _segment_format_ready() -> bool:
    """Compile the segment kernels before the first flush, or keep writing JSON."""
    try:
        from hft_platform.recorder import wal_segment

        wal_segment.warm_up()
        return True
    except Exception as exc:
        logger.error("wal_segment_format_unavailable_using_json", error=str(exc))
        return False


class _RetainedAfterFlushFailure:
    """The batch remains buffered, but it is not yet durable."""

    def __bool__(self) -> bool:
        return False


WAL_RETAINED = _RetainedAfterFlushFailure()


class _BufferedBeforeFlush:
    """Rows were accepted but no durability attempt has completed yet."""


WAL_BUFFERED = _BufferedBeforeFlush()


class WALWriter:
    def __init__(self, wal_dir: str):
        self.wal_dir = wal_dir
        os.makedirs(wal_dir, exist_ok=True)
        self._lock_fd = None
        # Disk space circuit breaker (EC-4)
        self._disk_min_mb = float(os.getenv("HFT_WAL_DISK_MIN_MB", "500"))
        self._disk_full = False
        self._disk_check_interval_s = 60.0
        self._last_disk_check_ts = float("-inf")
        self._disk_full_count = 0
        self._disk_pressure_policy = os.getenv("HFT_WAL_DISK_PRESSURE_POLICY", "halt").strip().lower()
        self._fsync_file_enabled = os.getenv("HFT_WAL_FILE_FSYNC", "1").lower() not in {"0", "false", "no", "off"}
        self._dir_fsync_min_ms = float(os.getenv("HFT_WAL_DIR_FSYNC_MIN_MS", "0") or "0")
        self._last_dir_fsync_ts = 0.0
        self._fsync_state_lock = threading.Lock()
        self._pending_dir_fsync = False
        try:
            self._metrics = MetricsRegistry.get()
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            self._metrics = None

    def _set_disk_pressure_metrics(self, avail_mb: float | None, active: bool, writer: str) -> None:
        if not self._metrics:
            return
        try:
            if avail_mb is not None:
                self._metrics.wal_disk_available_mb.set(float(avail_mb))
            # disk_pressure_level belongs to DiskPressureMonitor alone. This
            # writer used to clobber it with a free-space verdict (0 or 2),
            # which hid the monitor's real CRITICAL/HALT state from Prometheus
            # on 2026-07-24. Free-space pressure is reported by
            # wal_disk_circuit_breaker_active + wal_disk_available_mb instead.
            self._metrics.wal_disk_circuit_breaker_active.labels(writer=writer).set(1 if active else 0)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return

    def _record_wal_write_latency(self, writer: str, mode: str, elapsed_ms: float) -> None:
        if not self._metrics:
            return
        try:
            self._metrics.recorder_wal_write_latency_ms.labels(writer=writer, mode=mode).observe(elapsed_ms)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return

    def _record_fsync_latency(self, writer: str, target: str, elapsed_ms: float) -> None:
        if not self._metrics:
            return
        try:
            self._metrics.recorder_wal_fsync_latency_ms.labels(writer=writer, target=target).observe(elapsed_ms)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return

    def _handle_disk_pressure_skip(self, table: str, rows: int, *, writer: str) -> bool:
        self._disk_full_count += rows
        if self._metrics:
            try:
                self._metrics.recorder_wal_skipped_rows_total.labels(
                    writer=writer, table=table, reason="disk_full"
                ).inc(rows)
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))
                pass
        logger.warning(
            "WAL write skipped - disk full circuit breaker active",
            table=table,
            rows_skipped=rows,
            total_skipped=self._disk_full_count,
            policy=self._disk_pressure_policy,
            writer=writer,
        )
        if self._disk_pressure_policy == "raise":
            raise RuntimeError("WAL disk pressure circuit breaker active")
        return False

    def _maybe_fsync_file(self, fd: int, *, writer: str) -> None:
        if not self._fsync_file_enabled:
            return
        t0 = time.monotonic()
        os.fsync(fd)
        self._record_fsync_latency(writer, "file", (time.monotonic() - t0) * 1000.0)

    def _maybe_fsync_dir(self, dir_path: str, *, writer: str, force: bool = False) -> bool:
        """Sync ``dir_path`` unless a recent sync lets this one coalesce.

        Returns True when a sync ran. A coalesced call returns False and leaves the
        sync owed in ``_pending_dir_fsync``: the file just published is not durable
        until a later call (or ``sync_pending_directory``) runs the sync. A failed sync
        also stays owed. The owed flag is set and cleared only under
        ``_fsync_state_lock``, so a link made while another thread's sync is in
        flight is never reported as synced by that thread.
        """
        with self._fsync_state_lock:
            self._pending_dir_fsync = True
            now = time.monotonic()
            if (
                not force
                and self._last_dir_fsync_ts > 0
                and self._dir_fsync_min_ms > 0
                and (now - self._last_dir_fsync_ts) * 1000.0 < self._dir_fsync_min_ms
            ):
                return False
            dir_fd = os.open(dir_path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                t0 = time.monotonic()
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            self._last_dir_fsync_ts = time.monotonic()
            self._pending_dir_fsync = False
            self._record_fsync_latency(writer, "dir", (self._last_dir_fsync_ts - t0) * 1000.0)
            return True

    def sync_pending_directory(self) -> bool:
        """Complete a coalesced directory sync that is still owed.

        Returns True when no sync remains owed. Meant for shutdown and other
        points where no later write will run the deferred sync.
        """
        with self._fsync_state_lock:
            if not self._pending_dir_fsync:
                return True
        try:
            return self._maybe_fsync_dir(self.wal_dir, writer="wal", force=True)
        except OSError as exc:
            logger.error("wal_directory_sync_failed", error=str(exc), path=self.wal_dir)
            return False

    def _check_disk_space(self) -> bool:
        """Check available disk space; return True if sufficient."""
        now = time.monotonic()
        if now - self._last_disk_check_ts < self._disk_check_interval_s:
            return not self._disk_full
        self._last_disk_check_ts = now
        try:
            stat = os.statvfs(self.wal_dir)
            avail_mb = (stat.f_bavail * stat.f_frsize) / (1024 * 1024)
            self._set_disk_pressure_metrics(avail_mb, avail_mb < self._disk_min_mb, "wal")
            if avail_mb < self._disk_min_mb:
                if not self._disk_full:
                    logger.critical(
                        "WAL disk space below threshold, activating circuit breaker",
                        avail_mb=round(avail_mb, 1),
                        threshold_mb=self._disk_min_mb,
                    )
                self._disk_full = True
                return False
            if self._disk_full:
                logger.info(
                    "WAL disk space recovered, deactivating circuit breaker",
                    avail_mb=round(avail_mb, 1),
                )
            self._disk_full = False
            return True
        except OSError:
            self._set_disk_pressure_metrics(None, False, "wal")
            return True  # Fail open if statvfs unavailable

    async def write(self, table: str, data: list) -> bool:
        """Async append to local disk via thread pool with atomic write.

        Returns True if written, False if skipped (disk full).
        """
        if not self._check_disk_space():
            return self._handle_disk_pressure_skip(table, len(data), writer="wal")

        ts = int(timebase.now_ns())
        seq = next(_file_seq)
        filename = f"{self.wal_dir}/{table}_{ts}_{seq}.jsonl"

        loop = asyncio.get_running_loop()
        try:
            t0 = time.monotonic()
            await loop.run_in_executor(None, self._write_sync_atomic, filename, data)
            self._record_wal_write_latency("wal", "atomic", (time.monotonic() - t0) * 1000.0)
            logger.info("Wrote to WAL", table=table, count=len(data), file=filename)
            return True
        except Exception as e:
            logger.critical("WAL Write Failed!", error=str(e))
            return False

    def _write_sync_atomic(self, filename: str, data: list):
        """
        Atomic write: write to a temp file, then publish without replacement.
        This prevents partial reads by the loader.

        M2 (2026-04-25): cleanup uses ``finally:`` instead of ``except:`` so
        orphan tmpfiles are removed when Python unwinds on a write failure.
        A process killed before cleanup can still leave a temporary file for
        the startup sweep.
        """

        dir_path = os.path.dirname(filename)
        fd, tmp_path = tempfile.mkstemp(suffix=".tmp", dir=dir_path)
        try:
            with os.fdopen(fd, "w") as f:
                # Acquire exclusive lock during write
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                try:
                    for row in data:
                        f.write(_dumps(row) + "\n")
                    f.flush()
                    self._maybe_fsync_file(f.fileno(), writer="wal")
                finally:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)

            os.link(tmp_path, filename)
            os.unlink(tmp_path)

            self._maybe_fsync_dir(dir_path, writer="wal")
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                    if self._metrics:
                        try:
                            self._metrics.wal_orphan_tmp_cleaned_total.labels(location="wal_writer").inc()
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("operation_fallback", error=str(exc))
                except OSError as exc:
                    logger.warning("wal_orphan_tmp_unlink_failed", path=tmp_path, error=str(exc))

    def _write_sync(self, filename: str, data: list):
        """Legacy blocking write (kept for compatibility)."""
        with open(filename, "w") as f:
            for row in data:
                f.write(_dumps(row) + "\n")


class WALBatchWriter:
    """Coalesces multiple tables into one multi-table WAL file (CC-4, EC-3).

    Instead of creating a separate WAL file per table per flush,
    buffers rows and writes a single multi-table file per time window.
    Each table section is prefixed with a JSON header line:
        {"__wal_table__":"table_name","__row_count__":N}

    EC-3: Splits into new file when size exceeds HFT_WAL_FILE_MAX_MB.
    """

    def __init__(self, wal_dir: str):
        self._wal_dir = wal_dir
        os.makedirs(wal_dir, exist_ok=True)

        # Coalescing configuration
        self._batch_interval_ms = int(os.getenv("HFT_WAL_BATCH_INTERVAL_MS", "1000"))
        self._batch_max_rows = int(os.getenv("HFT_WAL_BATCH_MAX_ROWS", "5000"))

        self._failure_max_rows = max(100_000, self._batch_max_rows * 20)
        self._file_max_bytes = int(float(os.getenv("HFT_WAL_FILE_MAX_MB", "50")) * 1024 * 1024)

        # Internal state
        self._buffer: dict[str, list[dict[str, Any]]] = {}
        self._columnar_buffer: dict[str, list[tuple[list[str], list[list[Any]], int]]] = {}
        self._buffer_rows = 0
        self._buffer_bytes = 0  # Approximate
        self._lock = threading.Lock()
        # P0-I2 (2026-04-24): serialises the physical write phase
        # (``_write_batch_sync``) so the background timer thread and async
        # ``flush()`` (which offloads via run_in_executor) never enter the
        # critical section simultaneously. Without this, two threads can race
        # on the shared ``_file_seq`` counter and the parent directory fsync,
        # producing duplicate/racing WAL files.
        self._write_lock = threading.Lock()
        self._last_flush_ts = time.monotonic()

        # Disk space check (reuse WALWriter's approach)
        self._disk_min_mb = float(os.getenv("HFT_WAL_DISK_MIN_MB", "500"))
        self._disk_full = False
        self._disk_check_interval_s = 60.0
        self._last_disk_check_ts = float("-inf")
        self._disk_full_count = 0
        self._disk_pressure_policy = os.getenv("HFT_WAL_DISK_PRESSURE_POLICY", "halt").strip().lower()
        self._fsync_file_enabled = os.getenv("HFT_WAL_FILE_FSYNC", "1").lower() not in {"0", "false", "no", "off"}
        self._dir_fsync_min_ms = float(os.getenv("HFT_WAL_DIR_FSYNC_MIN_MS", "0") or "0")
        self._last_dir_fsync_ts = 0.0
        self._fsync_state_lock = threading.Lock()
        segment_requested = os.getenv("HFT_WAL_BINARY_MARKET_DATA", "0").strip().lower() in {"1", "true", "yes", "on"}
        self._segment_enabled = segment_requested and _segment_format_ready()
        try:
            self._metrics = MetricsRegistry.get()
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            self._metrics = None

        # Circuit breaker for merge-back retry in _flush_timer_loop
        self._merge_back_consecutive_failures: int = 0
        self._merge_back_max_failures: int = 3

        self._admission_stopped = False
        self._write_failing = False
        self._failure_generation = 0
        self._flush_in_progress = False
        self._inflight_rows = 0
        self._pending_dir_fsync = False
        self._final_flush = False
        self._timer_failure_callback: Callable[[], None] | None = None
        self._timer_success_callback: Callable[[int], None] | None = None

        # Background flush timer
        self._timer_running = True
        self._timer_thread = threading.Thread(
            target=self._flush_timer_loop,
            name="wal-batch-timer",
            daemon=True,
        )
        self._timer_thread.start()

    def _set_disk_pressure_metrics(self, avail_mb: float | None, active: bool) -> None:
        if not self._metrics:
            return
        try:
            if avail_mb is not None:
                self._metrics.wal_disk_available_mb.set(float(avail_mb))
            # See WALWriter._set_disk_pressure_metrics: disk_pressure_level is
            # owned exclusively by DiskPressureMonitor.
            self._metrics.wal_disk_circuit_breaker_active.labels(writer="wal_batch").set(1 if active else 0)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return

    def _record_wal_write_latency(self, mode: str, elapsed_ms: float) -> None:
        if not self._metrics:
            return
        try:
            self._metrics.recorder_wal_write_latency_ms.labels(writer="wal_batch", mode=mode).observe(elapsed_ms)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return

    def _record_fsync_latency(self, target: str, elapsed_ms: float) -> None:
        if not self._metrics:
            return
        try:
            self._metrics.recorder_wal_fsync_latency_ms.labels(writer="wal_batch", target=target).observe(elapsed_ms)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            return

    def _handle_disk_pressure_skip(self, table: str, rows: int) -> bool:
        self._disk_full_count += rows
        if self._metrics:
            try:
                self._metrics.recorder_wal_skipped_rows_total.labels(
                    writer="wal_batch",
                    table=table,
                    reason="disk_full",
                ).inc(rows)
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))
                pass
        logger.warning(
            "WAL batch add skipped - disk full circuit breaker active",
            table=table,
            rows_skipped=rows,
            total_skipped=self._disk_full_count,
            policy=self._disk_pressure_policy,
        )
        if self._disk_pressure_policy == "raise":
            raise RuntimeError("WAL batch disk pressure circuit breaker active")
        return False

    def _maybe_fsync_file(self, fd: int) -> None:
        if not self._fsync_file_enabled:
            return
        t0 = time.monotonic()
        os.fsync(fd)
        self._record_fsync_latency("file", (time.monotonic() - t0) * 1000.0)

    def _maybe_fsync_dir(self, dir_path: str, *, force: bool = False) -> bool:
        """Sync ``dir_path`` unless a recent sync lets this one coalesce.

        Returns True when a sync ran. A coalesced call returns False and leaves the
        sync owed in ``_pending_dir_fsync``: the file just published is not durable
        until a later flush, the timer or ``stop()`` runs it. A failed sync also
        stays owed. The final flush never coalesces.
        """
        with self._fsync_state_lock:
            self._pending_dir_fsync = True
            now = time.monotonic()
            if (
                not (force or self._final_flush)
                and self._last_dir_fsync_ts > 0
                and self._dir_fsync_min_ms > 0
                and (now - self._last_dir_fsync_ts) * 1000.0 < self._dir_fsync_min_ms
            ):
                return False
            dir_fd = os.open(dir_path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                t0 = time.monotonic()
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            self._last_dir_fsync_ts = time.monotonic()
            self._pending_dir_fsync = False
            self._record_fsync_latency("dir", (self._last_dir_fsync_ts - t0) * 1000.0)
            return True

    def _directory_sync_is_owed(self) -> bool:
        """True when a published file's directory sync is owed and the window allows it now.

        Reads without ``_fsync_state_lock`` so the event loop never waits behind a
        directory fsync that an executor thread is running.
        """
        if not getattr(self, "_pending_dir_fsync", False):
            return False
        if self._final_flush or self._dir_fsync_min_ms <= 0 or self._last_dir_fsync_ts <= 0:
            return True
        return (time.monotonic() - self._last_dir_fsync_ts) * 1000.0 >= self._dir_fsync_min_ms

    def _check_disk_space(self) -> bool:
        now = time.monotonic()
        if now - self._last_disk_check_ts < self._disk_check_interval_s:
            return not self._disk_full
        self._last_disk_check_ts = now
        try:
            stat = os.statvfs(self._wal_dir)
            avail_mb = (stat.f_bavail * stat.f_frsize) / (1024 * 1024)
            self._set_disk_pressure_metrics(avail_mb, avail_mb < self._disk_min_mb)
            was_full = self._disk_full
            self._disk_full = avail_mb < self._disk_min_mb
            if self._disk_full and not was_full:
                logger.critical(
                    "WAL batch disk space below threshold",
                    avail_mb=round(avail_mb, 1),
                )
            elif was_full and not self._disk_full:
                logger.info("WAL batch disk space recovered", avail_mb=round(avail_mb, 1))
            return not self._disk_full
        except OSError:
            self._set_disk_pressure_metrics(None, False)
            return True

    async def add(
        self, table: str, rows: list[dict[str, Any]], *, _report_buffered: bool = False
    ) -> bool | _RetainedAfterFlushFailure | _BufferedBeforeFlush:
        """Add rows to the bounded buffer, or refuse on disk pressure or capacity."""
        if not self._check_disk_space():
            return self._handle_disk_pressure_skip(table, len(rows))
        should_flush = False
        with self._lock:
            if self._write_failing and self._buffer_rows + self._inflight_rows + len(rows) > self._failure_max_rows:
                return self._reject_after_write_failure(table, len(rows))
            if table in self._columnar_buffer:
                self._columnar_buffer[table].append(([], [list(rows)], len(rows)))
            else:
                self._buffer.setdefault(table, []).extend(rows)
            self._buffer_rows += len(rows)
            # Approximate size tracking for EC-3 without serializing every row in hot path.
            # Real split sizing is enforced during _write_batch_sync.
            self._buffer_bytes += max(64, 96 * len(rows))

            if (
                self._buffer_rows >= self._batch_max_rows
                and not self._flush_in_progress
                and not self._admission_stopped
            ) or (self._buffer_rows + self._inflight_rows > self._failure_max_rows and not self._write_failing):
                should_flush = True
            retained = self._admission_stopped

        if should_flush:
            return True if await self.flush() else WAL_RETAINED

        if retained:
            return WAL_RETAINED
        return WAL_BUFFERED if _report_buffered else True

    async def add_columnar(
        self,
        table: str,
        column_names: list[str],
        column_data: list[list[Any]],
        row_count: int,
    ) -> bool | _RetainedAfterFlushFailure:
        """Add columnar rows to buffer without reconstructing row dicts in hot path."""
        if row_count <= 0 or not column_names or not column_data:
            return True
        if not self._check_disk_space():
            return self._handle_disk_pressure_skip(table, row_count)
        should_flush = False
        with self._lock:
            if self._write_failing and self._buffer_rows + self._inflight_rows + row_count > self._failure_max_rows:
                return self._reject_after_write_failure(table, row_count)
            self._columnar_buffer.setdefault(table, []).append((list(column_names), column_data, int(row_count)))
            self._buffer_rows += int(row_count)
            self._buffer_bytes += max(128, 64 * int(row_count))
            if (
                self._buffer_rows >= self._batch_max_rows
                and not self._flush_in_progress
                and not self._admission_stopped
            ) or (self._buffer_rows + self._inflight_rows > self._failure_max_rows and not self._write_failing):
                should_flush = True
            retained = self._admission_stopped

        if should_flush:
            return True if await self.flush() else WAL_RETAINED
        return WAL_RETAINED if retained else True

    def _reject_after_write_failure(self, table: str, rows: int) -> bool:
        logger.error("WAL batch buffer full; refusing rows", table=table, rows=rows)
        if self._metrics:
            try:
                self._metrics.recorder_wal_skipped_rows_total.labels(
                    writer="wal_batch", table=table, reason="write_failure"
                ).inc(rows)
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))
        return False

    async def flush(self) -> bool:
        """Flush coalesced buffer to disk."""
        while True:
            with self._lock:
                if not self._flush_in_progress:
                    if self._buffer_rows == 0 and not self._directory_sync_is_owed():
                        return True
                    self._flush_in_progress = True
                    flush_data = self._buffer
                    flush_columnar = self._columnar_buffer
                    self._buffer = {}
                    self._columnar_buffer = {}
                    flush_rows = self._buffer_rows
                    self._inflight_rows = flush_rows
                    flush_bytes = self._buffer_bytes
                    failure_generation = self._failure_generation
                    self._buffer_rows = 0
                    self._buffer_bytes = 0
                    self._last_flush_ts = time.monotonic()
                    break

            await asyncio.sleep(0.001)

        loop = asyncio.get_running_loop()
        cancelled = False
        try:
            t0 = time.monotonic()
            write_future = loop.run_in_executor(
                None,
                self._write_batch_sync,
                flush_data,
                flush_bytes,
                flush_columnar,
            )

            while True:
                try:
                    await asyncio.shield(write_future)
                    break
                except asyncio.CancelledError:
                    cancelled = True
            with self._lock:
                self._flush_in_progress = False
                self._inflight_rows = 0
                if self._failure_generation == failure_generation:
                    self._write_failing = False
                if self._failure_generation == failure_generation and self._buffer_rows == 0:
                    self._admission_stopped = False
                    self._merge_back_consecutive_failures = 0
            callback = self._timer_success_callback
            if callback is not None:
                try:
                    callback(timebase.now_ns())
                except Exception as exc:
                    logger.error("WAL flush success notification failed", error=str(exc))
            self._record_wal_write_latency("batch_flush", (time.monotonic() - t0) * 1000.0)
            logger.info(
                "WAL batch flush",
                tables=len(flush_data) + len(flush_columnar),
                rows=flush_rows,
            )
            if self._metrics:
                try:
                    self._metrics.wal_batch_flush_total.labels(result="ok").inc()
                except Exception as exc:
                    logger.debug("operation_fallback", error=str(exc))
                    pass
        except Exception as e:
            flush_rows = sum(map(len, flush_data.values())) + sum(
                count for segments in flush_columnar.values() for _, _, count in segments
            )
            logger.critical(
                "WAL batch write failed — merging data back for retry",
                error=str(e),
                rows=flush_rows,
            )
            # Merge failed data back into the active buffer so it can be retried
            # on the next flush cycle (same pattern as _flush_timer_loop).
            with self._lock:
                self._flush_in_progress = False
                self._inflight_rows = 0
                self._failure_generation += 1
                self._admission_stopped = True
                self._write_failing = True
                self._last_flush_ts = 0.0
                self._preserve_retry_order(flush_columnar)
                for table, rows_list in flush_data.items():
                    self._buffer[table] = rows_list + self._buffer.get(table, [])
                for table, cols_list in flush_columnar.items():
                    self._columnar_buffer[table] = cols_list + self._columnar_buffer.get(table, [])
                self._buffer_rows += flush_rows
                self._buffer_bytes += flush_bytes
            if self._metrics:
                try:
                    self._metrics.wal_batch_flush_total.labels(result="error").inc()
                except Exception as exc:
                    logger.debug("operation_fallback", error=str(exc))
                    pass
            if cancelled:
                raise asyncio.CancelledError from e
            return False

        if cancelled:
            raise asyncio.CancelledError
        return True

    def _preserve_retry_order(self, failed_columnar: dict[str, list[tuple[list[str], list[list[Any]], int]]]) -> None:
        """Place rows received during a failed columnar write after that write."""
        for table in failed_columnar:
            newer_rows = self._buffer.pop(table, [])
            if newer_rows:
                self._columnar_buffer.setdefault(table, []).insert(0, ([], [newer_rows], len(newer_rows)))

    def _write_batch_sync(
        self,
        data: dict[str, list[dict[str, Any]]],
        _approx_bytes: int,
        columnar_data: dict[str, list[tuple[list[str], list[list[Any]], int]]] | None = None,
    ) -> None:
        """Write multi-table WAL file(s) atomically. EC-3: splits on size limit.

        P0-I2: ``_write_lock`` serialises all physical writes so the background
        timer thread and the async ``flush()`` path (executor-scheduled) cannot
        enter this section concurrently. Lock is held for the entire write
        phase including tempfile create, fsync and publication.
        """
        with self._write_lock:
            self._write_batch_sync_locked(data, _approx_bytes, columnar_data)

    def _write_batch_sync_locked(
        self,
        data: dict[str, list[dict[str, Any]]],
        _approx_bytes: int,
        columnar_data: dict[str, list[tuple[list[str], list[list[Any]], int]]] | None = None,
    ) -> None:
        """Remove published rows from a failed batch before it is retried."""
        published: dict[tuple[str, str, int], int] = {}
        try:
            if self._pending_dir_fsync:
                self._maybe_fsync_dir(self._wal_dir)
            self._write_batch_sync_impl(data, columnar_data, published)
        except Exception:
            for (kind, table, index), count in published.items():
                if kind == "row":
                    del data[table][:count]
                else:
                    assert columnar_data is not None
                    names, columns, row_count = columnar_data[table][index]
                    columnar_data[table][index] = (names, [col[count:] for col in columns], row_count - count)
            raise

    def _write_batch_sync_impl(
        self,
        data: dict[str, list[dict[str, Any]]],
        columnar_data: dict[str, list[tuple[list[str], list[list[Any]], int]]] | None,
        published: dict[tuple[str, str, int], int],
    ) -> None:
        """Actual write implementation. MUST be called with ``_write_lock`` held."""
        current_bytes = 0
        current_lines: list[bytes] = []
        section_headers: list[tuple[int, str]] = []
        file_count = 0
        current_counts: dict[tuple[str, str, int], int] = {}
        columnar_data = columnar_data or {}

        def _header(table: str, count: int) -> bytes:
            return (
                _dumps_bytes(
                    {
                        "__wal_table__": table,
                        "__row_count__": count,
                        "__wal_version__": 2,
                        "__sha256__": "0" * 64,
                        "__wal_file_sections__": 9223372036854775807,
                        "__wal_file_sha256__": "0" * 64,
                    }
                )
                + b"\n"
            )

        def _flush_file() -> None:
            nonlocal current_bytes, current_lines, section_headers, file_count, current_counts
            if not current_lines:
                return
            sections = []
            for index, (header_index, table) in enumerate(section_headers):
                end = section_headers[index + 1][0] if index + 1 < len(section_headers) else len(current_lines)
                count = end - header_index - 1
                digest = hashlib.sha256(_dumps_bytes([table, count]) + b"\n")
                for line in current_lines[header_index + 1 : end]:
                    digest.update(line)
                sections.append([table, count, digest.hexdigest()])
            file_hash = hashlib.sha256(_dumps_bytes(sections)).hexdigest()
            for (header_index, table), (_, count, section_hash) in zip(section_headers, sections, strict=True):
                current_lines[header_index] = (
                    _dumps_bytes(
                        {
                            "__wal_table__": table,
                            "__row_count__": count,
                            "__wal_version__": 2,
                            "__sha256__": section_hash,
                            "__wal_file_sections__": len(sections),
                            "__wal_file_sha256__": file_hash,
                        }
                    )
                    + b"\n"
                )
            self._publish_batch_file(current_lines, _batch_name(".jsonl"), current_counts, published)
            file_count += 1
            current_lines = []
            section_headers = []
            current_bytes = 0
            current_counts = {}

        for table, rows in data.items():
            if not rows:
                continue
            if self._write_as_segments(table, ("row", table, 0), None, rows, len(rows), published):
                continue

            # Write table header
            header = _header(table, len(rows))
            header_bytes = len(header)

            # EC-3: Check if adding this table would exceed file limit
            if current_bytes > 0 and current_bytes + header_bytes > self._file_max_bytes:
                _flush_file()

            section_headers.append((len(current_lines), table))
            current_lines.append(header)
            current_bytes += header_bytes

            for idx, row in enumerate(rows):
                line = _dumps_bytes(row) + b"\n"
                line_bytes = len(line)

                # EC-3: Split mid-table if needed
                if current_bytes + line_bytes > self._file_max_bytes and current_bytes > 0:
                    _flush_file()
                    # Re-add header for continuation
                    # (loader will see multiple headers for same table — that's fine)
                    remaining = len(rows) - idx
                    cont_header = _header(table, remaining)
                    section_headers.append((len(current_lines), table))
                    current_lines.append(cont_header)
                    current_bytes += len(cont_header)

                current_lines.append(line)
                current_bytes += line_bytes
                key = ("row", table, 0)
                current_counts[key] = current_counts.get(key, 0) + 1

        for table, segments in columnar_data.items():
            for segment_index, (column_names, column_values, row_count) in enumerate(segments):
                if row_count <= 0:
                    continue
                source = ("columnar", table, segment_index)
                names = column_names or None
                values = column_values if column_names else column_values[0]
                if self._write_as_segments(table, source, names, values, row_count, published):
                    continue
                header = _header(table, row_count)
                header_bytes = len(header)
                if current_bytes > 0 and current_bytes + header_bytes > self._file_max_bytes:
                    _flush_file()
                section_headers.append((len(current_lines), table))
                current_lines.append(header)
                current_bytes += header_bytes
                col_names = tuple(column_names)
                for idx in range(row_count):
                    row = (
                        {name: column_values[col_i][idx] for col_i, name in enumerate(col_names)}
                        if col_names
                        else column_values[0][idx]
                    )
                    line = _dumps_bytes(row) + b"\n"
                    line_bytes = len(line)
                    if current_bytes + line_bytes > self._file_max_bytes and current_bytes > 0:
                        _flush_file()
                        remaining = row_count - idx
                        cont_header = _header(table, remaining)
                        section_headers.append((len(current_lines), table))
                        current_lines.append(cont_header)
                        current_bytes += len(cont_header)
                    current_lines.append(line)
                    current_bytes += line_bytes
                    key = ("columnar", table, segment_index)
                    current_counts[key] = current_counts.get(key, 0) + 1

        # Flush remaining
        _flush_file()

    def _publish_batch_file(
        self,
        chunks: Iterable[bytes | memoryview],
        name: str,
        counts: dict[tuple[str, str, int], int],
        published: dict[tuple[str, str, int], int],
    ) -> None:
        """Write and sync a private file, then expose it under its final name in one step."""
        dir_path = self._wal_dir
        fd, tmp_path = tempfile.mkstemp(suffix=".tmp", dir=dir_path)
        try:
            with os.fdopen(fd, "wb") as f:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                try:
                    for chunk in chunks:
                        f.write(chunk)
                    f.flush()
                    self._maybe_fsync_file(f.fileno())
                finally:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            os.link(tmp_path, f"{dir_path}/{name}")
            self._pending_dir_fsync = True

            for key, count in counts.items():
                published[key] = published.get(key, 0) + count
            os.unlink(tmp_path)
            self._maybe_fsync_dir(dir_path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                    if self._metrics:
                        try:
                            self._metrics.wal_orphan_tmp_cleaned_total.labels(location="wal_batch").inc()
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("operation_fallback", error=str(exc))
                except OSError as exc:
                    logger.warning("wal_orphan_tmp_unlink_failed", path=tmp_path, error=str(exc))

    def _write_as_segments(
        self,
        table: str,
        source: tuple[str, str, int],
        names: list[str] | None,
        values: list,
        row_count: int,
        published: dict[tuple[str, str, int], int],
    ) -> bool:
        """Write market data as binary segments; False leaves the rows to the JSON path.

        Nothing is published before every row has been converted, so a refusal never
        leaves part of the rows in both formats.
        """
        if not self._segment_enabled or table not in _MARKET_DATA_TABLES:
            return False
        from hft_platform.recorder import wal_segment

        try:
            if names is None:
                columns = wal_segment.columns_from_rows(values)
            else:
                columns = wal_segment.columns_from_lists(names, values, row_count)
        except wal_segment.SegmentUnsupported as exc:
            logger.warning("wal_segment_unsupported_using_json", table=table, rows=row_count, reason=str(exc))
            return False
        for start in range(0, row_count, wal_segment.MAX_SEGMENT_ROWS):
            part = columns.slice(start, min(start + wal_segment.MAX_SEGMENT_ROWS, row_count))
            self._publish_segment(part, {source: len(part)}, published)
        return True

    def _publish_segment(
        self,
        columns: Any,
        counts: dict[tuple[str, str, int], int],
        published: dict[tuple[str, str, int], int],
    ) -> None:
        from hft_platform.recorder import wal_segment

        name = _batch_name(wal_segment.SEGMENT_SUFFIX)
        chunks = wal_segment.encode_segment(columns, f"{name}:{os.getpid()}")
        self._publish_batch_file(chunks, name, counts, published)

    def _flush_timer_loop(self) -> None:
        """Background timer to flush on interval."""
        while self._timer_running:
            time.sleep(self._batch_interval_ms / 1000.0)
            if not self._timer_running:
                break
            with self._lock:
                elapsed_ms = (time.monotonic() - self._last_flush_ts) * 1000
                if (
                    getattr(self, "_flush_in_progress", False)
                    or (self._buffer_rows == 0 and not self._directory_sync_is_owed())
                    or elapsed_ms < self._batch_interval_ms
                ):
                    continue
                self._flush_in_progress = True
                # Swap to new empty dicts — new writers go to fresh buffers
                flush_data = self._buffer
                flush_columnar = self._columnar_buffer
                self._buffer = {}
                self._columnar_buffer = {}
                flush_rows = self._buffer_rows
                self._inflight_rows = flush_rows
                flush_bytes = self._buffer_bytes
                failure_generation = self._failure_generation
                self._buffer_rows = 0
                self._buffer_bytes = 0
                self._last_flush_ts = time.monotonic()

            if flush_data or flush_columnar or getattr(self, "_pending_dir_fsync", False):
                try:
                    t0 = time.monotonic()
                    self._write_batch_sync(flush_data, 0, flush_columnar)
                    written_at = timebase.now_ns()
                    self._record_wal_write_latency("batch_timer_flush", (time.monotonic() - t0) * 1000.0)
                    logger.info(
                        "WAL batch timer flush",
                        tables=len(flush_data) + len(flush_columnar),
                        rows=flush_rows,
                    )
                    if self._metrics:
                        try:
                            self._metrics.wal_batch_flush_total.labels(result="ok").inc()
                        except Exception as exc:
                            logger.debug("operation_fallback", error=str(exc))
                            pass
                    with self._lock:
                        self._flush_in_progress = False
                        self._inflight_rows = 0
                        if self._failure_generation == failure_generation:
                            self._write_failing = False
                        if self._failure_generation == failure_generation and self._buffer_rows == 0:
                            self._merge_back_consecutive_failures = 0
                            self._admission_stopped = False
                    if self._timer_success_callback is not None:
                        try:
                            self._timer_success_callback(written_at)
                        except Exception as exc:
                            logger.error("WAL timer success notification failed", error=str(exc))
                except Exception as e:
                    flush_rows = sum(map(len, flush_data.values())) + sum(
                        count for segments in flush_columnar.values() for _, _, count in segments
                    )
                    with self._lock:
                        self._flush_in_progress = False
                        self._inflight_rows = 0
                        self._failure_generation += 1
                        self._merge_back_consecutive_failures += 1
                        failures = self._merge_back_consecutive_failures
                        self._admission_stopped = True
                        self._write_failing = True
                        self._preserve_retry_order(flush_columnar)
                        for table, rows_list in flush_data.items():
                            self._buffer[table] = rows_list + self._buffer.get(table, [])
                        for table, cols_list in flush_columnar.items():
                            self._columnar_buffer[table] = cols_list + self._columnar_buffer.get(table, [])
                        self._buffer_rows += flush_rows
                        self._buffer_bytes += flush_bytes
                    if self._timer_failure_callback is not None:
                        try:
                            self._timer_failure_callback()
                        except Exception as exc:
                            logger.error("WAL timer failure notification failed", error=str(exc))
                    if failures >= self._merge_back_max_failures:
                        logger.critical(
                            "WAL write failures: retaining buffered data for retry",
                            rows=flush_rows,
                            consecutive_failures=failures,
                            error=str(e),
                        )
                    else:
                        logger.error("WAL batch timer flush failed; retaining data", error=str(e), rows=flush_rows)
                    if self._metrics:
                        try:
                            self._metrics.wal_batch_flush_total.labels(result="error").inc()
                        except Exception as exc:
                            logger.debug("operation_fallback", error=str(exc))

    def stop(self) -> None:
        """Stop the background timer and flush remaining data.

        The final flush completes every owed directory sync, coalescing or not.
        """
        self._final_flush = True
        self._timer_running = False
        if self._timer_thread is not None:
            self._timer_thread.join(timeout=5.0)
        # Final sync flush
        with self._lock:
            if self._buffer_rows > 0 or self._pending_dir_fsync:
                flush_data = self._buffer
                flush_columnar = self._columnar_buffer
                flush_rows = self._buffer_rows
                flush_bytes = self._buffer_bytes
                self._buffer = {}
                self._columnar_buffer = {}
                self._buffer_rows = 0
                self._buffer_bytes = 0
            else:
                flush_data = {}
                flush_columnar = {}
                flush_rows = 0
                flush_bytes = 0
        if flush_data or flush_columnar or self._pending_dir_fsync:
            try:
                t0 = time.monotonic()
                self._write_batch_sync(flush_data, 0, flush_columnar)
                self._record_wal_write_latency("batch_stop_flush", (time.monotonic() - t0) * 1000.0)
            except Exception as e:
                flush_rows = sum(map(len, flush_data.values())) + sum(
                    count for segments in flush_columnar.values() for _, _, count in segments
                )
                logger.error(
                    "WAL batch final flush failed — merging data back",
                    error=str(e),
                    rows=flush_rows,
                )
                # Merge failed data back so caller can inspect/retry
                with self._lock:
                    self._preserve_retry_order(flush_columnar)
                    for table, rows_list in flush_data.items():
                        self._buffer[table] = rows_list + self._buffer.get(table, [])
                    for table, cols_list in flush_columnar.items():
                        self._columnar_buffer[table] = cols_list + self._columnar_buffer.get(table, [])
                    self._buffer_rows += flush_rows
                    self._buffer_bytes += flush_bytes

                # Move to corrupt dir?
