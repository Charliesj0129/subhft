"""Tests for WALBatchWriter data recovery on async flush failure (P-20)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.recorder.wal import WALBatchWriter
from tests.unit.time_stub import sleepless_time
from tests.unit.wal_timer_guard import guard_wal_timer_threads


@pytest.fixture(autouse=True)
def _wal_timer_threads_end_with_the_test(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    yield from guard_wal_timer_threads(monkeypatch)


@pytest.fixture(autouse=True)
def _disable_fsync(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable fsync and set low disk threshold for test speed."""
    monkeypatch.setenv("HFT_WAL_FILE_FSYNC", "0")
    monkeypatch.setenv("HFT_WAL_DISK_MIN_MB", "1")
    # Large batch interval so background timer never fires during tests
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "60000")
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "99999")


@pytest.fixture()
def _mock_metrics() -> MagicMock:
    """Patch MetricsRegistry so WALBatchWriter.__init__ gets a mock."""
    mock = MagicMock()
    with patch("hft_platform.recorder.wal.MetricsRegistry") as registry_cls:
        registry_cls.get.return_value = mock
        yield mock


@pytest.fixture()
def batch_writer(tmp_path: Path, _mock_metrics: MagicMock) -> WALBatchWriter:
    writer = WALBatchWriter(str(tmp_path))
    yield writer
    writer.stop()


# ---------------------------------------------------------------------------
# P-20: Row-count-triggered flush must not lose data on write failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flush_failure_merges_data_back_into_buffer(
    batch_writer: WALBatchWriter,
    tmp_path: Path,
) -> None:
    """When flush() fails due to a write error, rows must be merged back
    into the active buffer so they can be retried — not silently dropped."""

    rows = [{"order_id": f"O{i}", "price": 100 * i} for i in range(5)]
    for row in rows:
        await batch_writer.add("orders", [row])

    assert batch_writer._buffer_rows == 5, "Pre-condition: rows buffered before flush"

    # Patch _write_batch_sync to raise so flush() fails
    with patch.object(batch_writer, "_write_batch_sync", side_effect=OSError("disk error")):
        result = await batch_writer.flush()

    assert result is False, "flush() should return False on write failure"

    # Data must still be accessible — not lost
    assert batch_writer._buffer_rows == 5, (
        f"Rows must be merged back into buffer after flush failure; got {batch_writer._buffer_rows}"
    )
    assert "orders" in batch_writer._buffer, "Table key must be present in recovered buffer"
    assert len(batch_writer._buffer["orders"]) == 5, "All 5 rows must be recoverable after flush failure"

    recovered_ids = {row["order_id"] for row in batch_writer._buffer["orders"]}
    expected_ids = {f"O{i}" for i in range(5)}
    assert recovered_ids == expected_ids, "Recovered rows must match original data"


@pytest.mark.asyncio
async def test_flush_failure_does_not_create_wal_file(
    batch_writer: WALBatchWriter,
    tmp_path: Path,
) -> None:
    """A failed flush must not leave partial WAL files on disk."""
    await batch_writer.add("orders", [{"order_id": "O1"}])

    with patch.object(batch_writer, "_write_batch_sync", side_effect=OSError("disk error")):
        await batch_writer.flush()

    jsonl_files = list(tmp_path.glob("*.jsonl"))
    assert not jsonl_files, "No WAL files should exist after a failed flush"


@pytest.mark.asyncio
async def test_flush_success_clears_buffer(
    batch_writer: WALBatchWriter,
    tmp_path: Path,
) -> None:
    """Sanity check: a successful flush clears the buffer."""
    await batch_writer.add("orders", [{"order_id": "O1"}])
    assert batch_writer._buffer_rows == 1

    result = await batch_writer.flush()

    assert result is True, "flush() should return True on success"
    assert batch_writer._buffer_rows == 0, "Buffer must be empty after successful flush"

    jsonl_files = list(tmp_path.glob("*.jsonl"))
    assert len(jsonl_files) == 1, "Exactly one WAL file should be written on success"


@pytest.mark.asyncio
async def test_flush_recovers_columnar_data_on_failure(
    batch_writer: WALBatchWriter,
    tmp_path: Path,
) -> None:
    """Columnar buffer data must also be recovered on flush failure."""
    column_names = ["symbol", "price", "qty"]
    column_data = [["TSMC", "2330"], [150000, 151000], [10, 5]]
    await batch_writer.add_columnar("hft.market_data", column_names, column_data, 2)

    assert batch_writer._buffer_rows == 2

    with patch.object(batch_writer, "_write_batch_sync", side_effect=RuntimeError("ch down")):
        result = await batch_writer.flush()

    assert result is False
    assert batch_writer._buffer_rows == 2, "Columnar rows must be merged back into buffer after flush failure"
    assert "hft.market_data" in batch_writer._columnar_buffer, "Columnar table key must be present after recovery"
    assert len(batch_writer._columnar_buffer["hft.market_data"]) >= 1, (
        "At least one columnar segment must be recoverable"
    )


# ---------------------------------------------------------------------------
# Circuit breaker tests for _flush_timer_loop merge-back
# ---------------------------------------------------------------------------


def _run_timer_flush_once(writer: WALBatchWriter) -> None:
    """Run the actual timer loop once without waiting for the timer."""
    writer._last_flush_ts = time.monotonic() - 9999.0
    writer._timer_running = True
    original_write = writer._write_batch_sync

    def write_once(*args):
        writer._timer_running = False
        return original_write(*args)

    with patch.object(writer, "_write_batch_sync", side_effect=write_once):
        with patch("hft_platform.recorder.wal.time", sleepless_time(return_value=None)):
            writer._flush_timer_loop()


@pytest.mark.asyncio
async def test_circuit_breaker_retains_data_after_max_failures(
    batch_writer: WALBatchWriter,
    tmp_path: Path,
) -> None:
    """Repeated failures retain buffered rows and mark the retry state."""
    max_failures = batch_writer._merge_back_max_failures  # default 3

    with patch.object(batch_writer, "_write_batch_sync", side_effect=OSError("disk full")):
        for attempt in range(max_failures):
            # Re-add rows each time (previous iterations merge back)
            if batch_writer._buffer_rows == 0:
                await batch_writer.add("orders", [{"order_id": f"O{attempt}"}])
            _run_timer_flush_once(batch_writer)

        rows_after_trip = batch_writer._buffer_rows

    assert rows_after_trip == 1
    assert batch_writer._merge_back_consecutive_failures == max_failures
    assert batch_writer._admission_stopped is True


@pytest.mark.asyncio
async def test_circuit_breaker_resets_on_successful_flush(
    batch_writer: WALBatchWriter,
    tmp_path: Path,
) -> None:
    """Consecutive failure counter resets to 0 after a successful timer-loop flush."""
    # Simulate two consecutive failures (below threshold)
    batch_writer._merge_back_consecutive_failures = 2

    await batch_writer.add("orders", [{"order_id": "O1"}])

    # Successful flush via timer-loop path (no mock — real write)
    _run_timer_flush_once(batch_writer)

    assert batch_writer._buffer_rows == 0, "Buffer must be empty after successful flush"
    assert batch_writer._merge_back_consecutive_failures == 0, (
        "Consecutive failure counter must reset to 0 after a successful timer-loop flush"
    )


@pytest.mark.asyncio
async def test_circuit_breaker_merges_back_below_threshold(
    batch_writer: WALBatchWriter,
    tmp_path: Path,
) -> None:
    """Below the failure threshold, data is still merged back for retry."""
    # max_failures = 3 → first 2 failures should still merge back
    await batch_writer.add("orders", [{"order_id": "O1", "price": 100}])
    assert batch_writer._buffer_rows == 1

    with patch.object(batch_writer, "_write_batch_sync", side_effect=OSError("transient error")):
        # First failure — counter becomes 1 (below threshold 3)
        _run_timer_flush_once(batch_writer)

    assert batch_writer._buffer_rows == 1, "Data must be merged back on first failure (below threshold)"
    assert batch_writer._merge_back_consecutive_failures == 1, "Failure counter must be 1 after first failure"
