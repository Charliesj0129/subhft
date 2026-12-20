"""Cancellation must not discard in-flight WAL batches."""

import asyncio
from pathlib import Path

import pytest

from hft_platform.recorder.wal import WALBatchWriter


@pytest.mark.asyncio
@pytest.mark.parametrize("columnar", [False, True])
async def test_flush_cancelled_during_failed_write_retains_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, columnar: bool
) -> None:
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    monkeypatch.setenv("HFT_WAL_DISK_MIN_MB", "1")
    writer = WALBatchWriter(str(tmp_path))
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    future = loop.create_future()

    def start_write(*args: object) -> asyncio.Future[None]:
        started.set()
        return future

    monkeypatch.setattr(loop, "run_in_executor", start_write)
    try:
        if columnar:
            assert await writer.add_columnar("orders", ["id"], [[7]], 1)
        else:
            assert await writer.add("orders", [{"id": 7}])
        task = asyncio.create_task(writer.flush())
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()

        loop.call_soon(future.set_exception, OSError("injected disk failure"))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        assert writer._buffer_rows == 1
        if columnar:
            assert writer._columnar_buffer["orders"][0][1] == [[7]]
        else:
            assert writer._buffer["orders"] == [{"id": 7}]
        assert writer._admission_stopped
    finally:
        monkeypatch.setattr(writer, "_write_batch_sync", lambda *args: None)
        writer.stop()


@pytest.mark.asyncio
async def test_flush_cancelled_during_successful_write_does_not_requeue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    monkeypatch.setenv("HFT_WAL_DISK_MIN_MB", "1")
    writer = WALBatchWriter(str(tmp_path))
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    future = loop.create_future()

    def start_write(*args: object) -> asyncio.Future[None]:
        started.set()
        return future

    monkeypatch.setattr(loop, "run_in_executor", start_write)
    try:
        assert await writer.add("orders", [{"id": 7}])
        task = asyncio.create_task(writer.flush())
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        loop.call_soon(future.set_result, None)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        assert writer._buffer_rows == 0
        assert not writer._admission_stopped
    finally:
        writer.stop()
