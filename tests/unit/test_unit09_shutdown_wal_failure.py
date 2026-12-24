"""WAL-first shutdown must surface unsuccessful durability attempts."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.recorder.mode import RecorderMode
from hft_platform.recorder.wal_first import WALFirstWriter
from hft_platform.recorder.worker import RecorderService


@pytest.mark.asyncio
async def test_wal_first_flush_propagates_failure() -> None:
    batch = MagicMock()
    batch.flush = AsyncMock(return_value=False)
    writer = WALFirstWriter(batch, MagicMock())

    assert await writer.flush() is False


@pytest.mark.asyncio
async def test_shutdown_wal_flush_failure_marks_unhealthy() -> None:
    worker = RecorderService.__new__(RecorderService)
    worker.batchers = {}
    worker.writer = MagicMock(shutdown=AsyncMock())
    worker.healthy = True
    worker.health_tracker = MagicMock()
    batch = MagicMock(flush=AsyncMock(return_value=False))
    worker._wal_first_writer = WALFirstWriter(batch, MagicMock())

    with (
        patch("hft_platform.recorder.worker.logger") as logger,
        patch("hft_platform.observability.metrics.MetricsRegistry.get") as metrics,
    ):
        await worker._shutdown_flush()

    assert worker.healthy is False
    worker.health_tracker.record_event.assert_called_once_with("data_loss")
    metrics.return_value.recorder_failures_total.inc.assert_called_once()
    logger.error.assert_called_once()
    worker.writer.shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_shutdown_drain_rejected_wal_write_marks_unhealthy() -> None:
    worker = RecorderService.__new__(RecorderService)
    worker.queue = asyncio.Queue()
    worker.queue.put_nowait({"topic": "orders", "data": {"sequence": 1}})
    worker._mode = RecorderMode.WAL_FIRST
    worker._wal_first_writer = MagicMock(write=AsyncMock(return_value=False))
    worker.healthy = True
    worker.health_tracker = MagicMock()

    with patch("hft_platform.observability.metrics.MetricsRegistry.get") as metrics:
        drained = await worker._drain_queue_into_batchers()

    assert drained == 0
    assert worker.healthy is False
    worker.health_tracker.record_event.assert_called_once_with("data_loss")
    metrics.return_value.recorder_failures_total.inc.assert_called_once()


@pytest.mark.asyncio
async def test_shutdown_wal_flush_exception_marks_unhealthy() -> None:
    worker = RecorderService.__new__(RecorderService)
    worker.batchers = {}
    worker.writer = MagicMock(shutdown=AsyncMock())
    worker.healthy = True
    worker.health_tracker = MagicMock()
    worker._wal_first_writer = MagicMock(flush=AsyncMock(side_effect=OSError("disk unavailable")))

    with patch("hft_platform.observability.metrics.MetricsRegistry.get") as metrics:
        await worker._shutdown_flush()

    assert worker.healthy is False
    worker.health_tracker.record_event.assert_called_once_with("data_loss")
    metrics.return_value.recorder_failures_total.inc.assert_called_once()
    worker.writer.shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_shutdown_drain_wal_write_exception_marks_unhealthy() -> None:
    worker = RecorderService.__new__(RecorderService)
    worker.queue = asyncio.Queue()
    worker.queue.put_nowait({"topic": "orders", "data": {"sequence": 1}})
    worker._mode = RecorderMode.WAL_FIRST
    worker._wal_first_writer = MagicMock(write=AsyncMock(side_effect=OSError("disk unavailable")))
    worker.healthy = True
    worker.health_tracker = MagicMock()

    with patch("hft_platform.observability.metrics.MetricsRegistry.get") as metrics:
        drained = await worker._drain_queue_into_batchers()

    assert drained == 0
    assert worker.healthy is False
    worker.health_tracker.record_event.assert_called_once_with("data_loss")
    metrics.return_value.recorder_failures_total.inc.assert_called_once()
