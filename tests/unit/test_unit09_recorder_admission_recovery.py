"""Regression coverage for WAL admission, retained rows, and DLQ archive retry."""

import asyncio
import errno
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.recorder._loader_dlq import replay_dlq
from hft_platform.recorder._loader_wal import _archive_without_overwrite
from hft_platform.recorder.batcher import Batcher
from hft_platform.recorder.disk_monitor import DiskPressureLevel
from hft_platform.recorder.health import PipelineHealthTracker
from hft_platform.recorder.mode import RecorderMode
from hft_platform.recorder.wal import WAL_RETAINED, WALBatchWriter
from hft_platform.recorder.wal_first import WALFirstWriter
from hft_platform.recorder.worker import RecorderService


def test_wal_failure_degrades_pipeline_without_data_loss():
    tracker = PipelineHealthTracker()
    tracker.record_event("wal_failure")
    health = tracker.get_health()
    assert health["state"] == "DEGRADED"
    assert health["event_counts"] == {"wal_failure": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("columnar", [False, True])
async def test_wal_threshold_crossing_persists_all_rows(tmp_path, monkeypatch, columnar):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "5")
    writer = WALBatchWriter(str(tmp_path))
    assert await writer.add("orders", [{"id": i} for i in range(4)]) is True
    if columnar:
        result = await writer.add_columnar("orders", ["id"], [[4, 5]], 2)
    else:
        result = await writer.add("orders", [{"id": 4}, {"id": 5}])
    assert result is True
    records = [json.loads(line) for path in tmp_path.glob("batch_*.jsonl") for line in path.read_text().splitlines()]
    assert [row["id"] for row in records if "id" in row] == list(range(6))
    writer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("columnar", [False, True])
async def test_wal_inflight_flush_accepts_new_rows(tmp_path, monkeypatch, columnar):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "2")
    writer = WALBatchWriter(str(tmp_path))
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), loop.create_future()
    real_executor = loop.run_in_executor

    def executor(*args):
        started.set()
        return release

    assert await writer.add("orders", [{"id": 1}]) is True
    monkeypatch.setattr(loop, "run_in_executor", executor)
    flushing = asyncio.create_task(writer.flush())
    await asyncio.wait_for(started.wait(), 2)
    if columnar:
        result = await writer.add_columnar("orders", ["id"], [[2, 3]], 2)
    else:
        result = await writer.add("orders", [{"id": 2}, {"id": 3}])
    buffered_rows = writer._buffer_rows
    release.set_result(None)
    assert await flushing
    monkeypatch.setattr(loop, "run_in_executor", real_executor)
    assert await writer.flush()
    writer.stop()
    assert result is True
    assert buffered_rows == 2


@pytest.mark.asyncio
async def test_retry_inflight_keeps_new_buffer_marked_retained(tmp_path, monkeypatch):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    writer = WALBatchWriter(str(tmp_path))
    writer._failure_max_rows = 3
    assert await writer.add("orders", [{"id": 1}]) is True
    real_write = writer._write_batch_sync
    monkeypatch.setattr(writer, "_write_batch_sync", MagicMock(side_effect=OSError("disk failure")))
    assert await writer.flush() is False
    monkeypatch.setattr(writer, "_write_batch_sync", real_write)
    loop = asyncio.get_running_loop()
    real_executor = loop.run_in_executor
    started, release = asyncio.Event(), loop.create_future()

    def executor(*_args):
        started.set()
        return release

    monkeypatch.setattr(loop, "run_in_executor", executor)
    retry = asyncio.create_task(writer.flush())
    await asyncio.wait_for(started.wait(), 2)
    during_retry = await writer.add("orders", [{"id": 2}])
    release.set_result(None)
    assert await retry
    after_retry = await writer.add("orders", [{"id": 3}, {"id": 4}])
    monkeypatch.setattr(loop, "run_in_executor", real_executor)
    assert await writer.flush()
    writer.stop()
    assert during_retry is WAL_RETAINED
    assert after_retry is WAL_RETAINED


@pytest.mark.asyncio
async def test_wal_first_retained_rows_mark_unhealthy_without_data_loss(tmp_path, monkeypatch):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "1")
    batch = WALBatchWriter(str(tmp_path))
    real_write = batch._write_batch_sync
    monkeypatch.setattr(batch, "_write_batch_sync", MagicMock(side_effect=OSError("disk failure")))
    disk = MagicMock()
    disk.get_level.return_value = DiskPressureLevel.OK
    wal = WALFirstWriter(batch, disk)
    queue = asyncio.Queue()
    with patch("hft_platform.recorder.worker.DataWriter"):
        worker = RecorderService(queue)
    worker._mode = RecorderMode.WAL_FIRST
    worker.last_write_ok = 123
    worker.health_tracker = MagicMock()
    worker.recover_wal = AsyncMock()
    worker._shutdown_flush = AsyncMock()
    worker._flush_loop = AsyncMock(side_effect=asyncio.CancelledError)
    queue.put_nowait({"topic": "orders", "data": {"id": 1}})
    with (
        patch("hft_platform.recorder.disk_monitor.DiskPressureMonitor", return_value=disk),
        patch("hft_platform.recorder.wal.WALBatchWriter", return_value=batch),
        patch("hft_platform.recorder.wal_first.WALFirstWriter", return_value=wal),
        patch("hft_platform.observability.metrics.MetricsRegistry.get") as metrics,
    ):
        task = asyncio.create_task(worker.run())
        await asyncio.wait_for(queue.join(), 2)
        assert worker.healthy is False
        assert worker.last_write_ok == 123
        assert all(call.args[0] != "data_loss" for call in worker.health_tracker.record_event.call_args_list)
        metrics.return_value.recorder_failures_total.inc.assert_called()
        queue.put_nowait({"topic": "orders", "data": {"id": 2}})
        await asyncio.wait_for(queue.join(), 2)
        assert worker.last_write_ok == 123
        assert all(call.args[0] != "data_loss" for call in worker.health_tracker.record_event.call_args_list)
        task.cancel()
        await task
    assert batch._buffer_rows == 2
    monkeypatch.setattr(batch, "_write_batch_sync", real_write)
    assert await batch.flush()
    records = [json.loads(line) for path in tmp_path.glob("batch_*.jsonl") for line in path.read_text().splitlines()]
    assert [row["id"] for row in records if "id" in row] == [1, 2]
    batch.stop()


@pytest.mark.asyncio
async def test_wal_first_last_write_ok_advances_only_after_flush(tmp_path, monkeypatch):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "2")
    batch = WALBatchWriter(str(tmp_path))
    disk = MagicMock()
    disk.get_level.return_value = DiskPressureLevel.OK
    wal = WALFirstWriter(batch, disk)
    queue = asyncio.Queue()
    with patch("hft_platform.recorder.worker.DataWriter"):
        worker = RecorderService(queue)
    worker._mode = RecorderMode.WAL_FIRST
    worker.last_write_ok = 123
    worker.recover_wal = AsyncMock()
    worker._shutdown_flush = AsyncMock()
    with (
        patch("hft_platform.recorder.disk_monitor.DiskPressureMonitor", return_value=disk),
        patch("hft_platform.recorder.wal.WALBatchWriter", return_value=batch),
        patch("hft_platform.recorder.wal_first.WALFirstWriter", return_value=wal),
    ):
        task = asyncio.create_task(worker.run())
        try:
            queue.put_nowait({"topic": "orders", "data": {"id": 1}})
            await asyncio.wait_for(queue.join(), 2)
            assert worker.last_write_ok == 123
            queue.put_nowait({"topic": "orders", "data": {"id": 2}})
            await asyncio.wait_for(queue.join(), 2)
            assert worker.last_write_ok > 123
            assert batch._buffer_rows == 0
            assert len(list(tmp_path.glob("batch_*.jsonl"))) == 1
        finally:
            task.cancel()
            await task
            batch.stop()


@pytest.mark.asyncio
async def test_timer_flush_failure_marks_recorder_unhealthy_without_new_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "5")
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "100")
    batch = WALBatchWriter(str(tmp_path))
    real_write = batch._write_batch_sync
    monkeypatch.setattr(batch, "_write_batch_sync", MagicMock(side_effect=OSError("disk failure")))
    disk = MagicMock()
    disk.get_level.return_value = DiskPressureLevel.OK
    wal = WALFirstWriter(batch, disk)
    queue = asyncio.Queue()
    with patch("hft_platform.recorder.worker.DataWriter"):
        worker = RecorderService(queue)
    worker._mode = RecorderMode.WAL_FIRST
    worker.last_write_ok = 123
    worker.health_tracker = MagicMock()
    worker.recover_wal = AsyncMock()
    worker._shutdown_flush = AsyncMock()
    queue.put_nowait({"topic": "orders", "data": {"id": 1}})
    try:
        with (
            patch("hft_platform.recorder.disk_monitor.DiskPressureMonitor", return_value=disk),
            patch("hft_platform.recorder.wal.WALBatchWriter", return_value=batch),
            patch("hft_platform.recorder.wal_first.WALFirstWriter", return_value=wal),
        ):
            task = asyncio.create_task(worker.run())
            await asyncio.wait_for(queue.join(), 2)

            async def wait_unhealthy():
                while worker.healthy:
                    await asyncio.sleep(0.001)

            try:
                await asyncio.wait_for(wait_unhealthy(), 1)
                assert batch._buffer_rows == 1
                assert worker.last_write_ok == 123
                assert all(call.args[0] != "data_loss" for call in worker.health_tracker.record_event.call_args_list)
                monkeypatch.setattr(batch, "_write_batch_sync", real_write)

                async def wait_persisted():
                    while worker.last_write_ok == 123:
                        await asyncio.sleep(0.001)

                await asyncio.wait_for(wait_persisted(), 1)
                assert batch._buffer_rows == 0
                records = [
                    json.loads(line)
                    for path in tmp_path.glob("batch_*.jsonl")
                    for line in path.read_text().splitlines()
                ]
                assert [row["id"] for row in records if "id" in row] == [1]
            finally:
                task.cancel()
                await task
    finally:
        monkeypatch.setattr(batch, "_write_batch_sync", lambda *args: None)
        batch.stop()


def test_dlq_archive_retry_same_content_avoids_reinsert(tmp_path, monkeypatch):
    dlq, archive = tmp_path / "dlq", tmp_path / "archive"
    dlq.mkdir()
    archive.mkdir()
    source, destination = dlq / "orders_123.jsonl", archive / "orders_123.jsonl"
    source.write_text('{"id":1}\n')
    real_link, real_unlink = os.link, os.unlink

    def link(src, dst):
        if src == str(source):
            raise OSError(errno.EXDEV, "cross-device")
        return real_link(src, dst)

    def unlink(path):
        if path == str(source):
            raise OSError("interrupted before source removal")
        return real_unlink(path)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "link", link)
        scoped.setattr(os, "unlink", unlink)
        with pytest.raises(OSError, match="interrupted"):
            _archive_without_overwrite(str(source), str(destination))
    assert source.exists() and destination.exists()
    assert not os.path.samefile(source, destination)
    svc = MagicMock(dlq_dir=str(dlq), archive_dir=str(archive))

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "link", link)
        result = replay_dlq(svc)
    assert result["replayed"] == 1
    assert result["failed"] == 0
    svc.insert_batch.assert_not_called()
    assert not source.exists()
    assert destination.read_text() == '{"id":1}\n'


@pytest.mark.asyncio
async def test_direct_recorder_retained_flush_degrades_without_advancing_timestamp(tmp_path, monkeypatch):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "1")
    batch = WALBatchWriter(str(tmp_path))
    real_write = batch._write_batch_sync
    monkeypatch.setattr(batch, "_write_batch_sync", MagicMock(side_effect=OSError("disk failure")))
    queue = asyncio.Queue()
    worker = RecorderService(queue)
    worker._mode = RecorderMode.DIRECT
    worker.last_write_ok = 123
    worker.writer._wal_batch_enabled = True
    worker.writer._wal_batch_writer = batch
    worker.writer.ch_enabled = False
    worker.writer.connect_async = AsyncMock()
    worker.recover_wal = AsyncMock()
    worker._shutdown_flush = AsyncMock()
    worker.batchers["orders"] = Batcher("orders", writer=worker.writer, health_tracker=worker.health_tracker)
    worker.batchers["orders"].flush_limit = 1
    task = asyncio.create_task(worker.run())
    try:
        queue.put_nowait({"topic": "orders", "data": {"id": 1}})
        await asyncio.wait_for(queue.join(), 2)
        assert worker.healthy is False
        assert worker.last_write_ok == 123
        assert worker.get_health()["event_counts"].get("data_loss", 0) == 0
        assert batch._buffer_rows == 1
        assert not list(tmp_path.glob("emergency_*.jsonl"))
        monkeypatch.setattr(batch, "_write_batch_sync", real_write)
        assert await batch.flush()
        await asyncio.sleep(0)
        assert worker.last_write_ok > 123
        records = [
            json.loads(line) for path in tmp_path.glob("batch_*.jsonl") for line in path.read_text().splitlines()
        ]
        assert [row["id"] for row in records if "id" in row] == [1]
    finally:
        task.cancel()
        await task
        batch.stop()


@pytest.mark.asyncio
async def test_shutdown_flush_retained_rows_do_not_report_data_loss(tmp_path, monkeypatch):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    batch = WALBatchWriter(str(tmp_path))
    monkeypatch.setattr(batch, "_write_batch_sync", MagicMock(side_effect=OSError("disk failure")))
    assert await batch.add("orders", [{"id": 1}]) is True
    worker = RecorderService.__new__(RecorderService)
    worker.batchers = {}
    worker.writer = MagicMock(shutdown=AsyncMock())
    worker.healthy = True
    worker.health_tracker = MagicMock()
    worker._wal_first_writer = WALFirstWriter(batch, MagicMock())
    try:
        await worker._shutdown_flush()
        assert not worker.healthy
        worker.health_tracker.record_event.assert_called_once_with("wal_failure")
        assert batch._buffer_rows == 1
    finally:
        monkeypatch.setattr(batch, "_write_batch_sync", lambda *args: None)
        batch.stop()


@pytest.mark.asyncio
async def test_wal_first_success_notification_waits_for_retained_buffer(tmp_path, monkeypatch):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    batch = WALBatchWriter(str(tmp_path))
    real_write = batch._write_batch_sync
    monkeypatch.setattr(batch, "_write_batch_sync", MagicMock(side_effect=OSError("disk failure")))
    assert await batch.add("orders", [{"id": 1}]) is True
    assert await batch.flush() is False
    worker = RecorderService.__new__(RecorderService)
    worker._wal_first_writer = WALFirstWriter(batch, MagicMock())
    worker.last_write_ok = 123
    try:
        worker._record_wal_timer_success(456)
        assert worker.last_write_ok == 123
        monkeypatch.setattr(batch, "_write_batch_sync", real_write)
        assert await batch.flush()
        worker._record_wal_timer_success(789)
        assert worker.last_write_ok == 789
    finally:
        batch.stop()


def test_cross_device_archive_collision_preserves_both_files(tmp_path, monkeypatch):
    source = tmp_path / "source.jsonl"
    destination = tmp_path / "archive.jsonl"
    source.write_text('{"id":1}\n')
    destination.write_text('{"id":2}\n')
    real_link = os.link

    def link(src, dst):
        if src == str(source):
            raise OSError(errno.EXDEV, "cross-device")
        return real_link(src, dst)

    monkeypatch.setattr(os, "link", link)
    with pytest.raises(FileExistsError):
        _archive_without_overwrite(str(source), str(destination))
    assert source.read_text() == '{"id":1}\n'
    assert destination.read_text() == '{"id":2}\n'


@pytest.mark.asyncio
async def test_direct_timer_failure_marks_unhealthy_then_records_success(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "10")
    batch = WALBatchWriter(str(tmp_path))
    real_write = batch._write_batch_sync
    monkeypatch.setattr(batch, "_write_batch_sync", MagicMock(side_effect=OSError("disk failure")))
    queue = asyncio.Queue()
    worker = RecorderService(queue)
    worker._mode = RecorderMode.DIRECT
    worker.last_write_ok = 123
    worker.writer._wal_batch_enabled = True
    worker.writer._wal_batch_writer = batch
    worker.writer.ch_enabled = False
    worker.writer.connect_async = AsyncMock()
    worker.recover_wal = AsyncMock()
    worker._shutdown_flush = AsyncMock()
    worker.batchers["orders"] = Batcher("orders", writer=worker.writer, health_tracker=worker.health_tracker)
    worker.batchers["orders"].flush_limit = 1
    task = asyncio.create_task(worker.run())
    try:
        queue.put_nowait({"topic": "orders", "data": {"id": 1}})
        await asyncio.wait_for(queue.join(), 2)

        async def wait_for_failure():
            while worker.healthy:
                await asyncio.sleep(0.001)

        await asyncio.wait_for(wait_for_failure(), 2)
        assert worker.last_write_ok == 123
        assert worker.get_health()["event_counts"].get("data_loss", 0) == 0
        monkeypatch.setattr(batch, "_write_batch_sync", real_write)

        async def wait_for_success():
            while worker.last_write_ok == 123:
                await asyncio.sleep(0.001)

        await asyncio.wait_for(wait_for_success(), 2)
        assert batch._buffer_rows == 0
        records = [
            json.loads(line) for path in tmp_path.glob("batch_*.jsonl") for line in path.read_text().splitlines()
        ]
        assert [row["id"] for row in records if "id" in row] == [1]
    finally:
        monkeypatch.setattr(batch, "_write_batch_sync", real_write)
        task.cancel()
        await task
        batch.stop()


def test_cross_device_existing_archive_retry_needs_no_new_copy(tmp_path, monkeypatch):
    source = tmp_path / "source.jsonl"
    destination = tmp_path / "archive.jsonl"
    source.write_text('{"id":1}\n')
    destination.write_text('{"id":1}\n')
    real_link = os.link

    def link(src, dst):
        if src == str(source):
            raise OSError(errno.EXDEV, "cross-device")
        return real_link(src, dst)

    monkeypatch.setattr(os, "link", link)
    monkeypatch.setattr("hft_platform.recorder._loader_wal.tempfile.mkstemp", MagicMock(side_effect=OSError("full")))
    _archive_without_overwrite(str(source), str(destination))
    assert not source.exists()
    assert destination.read_text() == '{"id":1}\n'
