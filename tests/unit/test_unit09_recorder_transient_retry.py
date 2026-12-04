import asyncio
import errno
import json
import os
import threading
from unittest.mock import MagicMock

import pytest

from hft_platform.recorder._loader_wal import process_single_file
from hft_platform.recorder.disk_monitor import DiskPressureLevel
from hft_platform.recorder.wal import WAL_RETAINED, WALBatchWriter
from hft_platform.recorder.wal_first import WALFirstWriter


@pytest.mark.asyncio
@pytest.mark.parametrize("columnar", [False, True])
async def test_transient_failure_accepts_until_capacity_and_retries_in_order(tmp_path, monkeypatch, columnar):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "1")
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "4")
    writer = WALBatchWriter(str(tmp_path))
    writer._failure_max_rows = 4
    writer._timer_running = False
    writer._timer_thread.join(timeout=1)
    writer._metrics = MagicMock()
    actual_write = writer._write_batch_sync
    monkeypatch.setattr(writer, "_write_batch_sync", MagicMock(side_effect=OSError("transient")))
    assert await writer.add("orders", [{"id": 1}])
    assert not await writer.flush()
    if columnar:
        assert await writer.add_columnar("orders", ["id"], [[2, 3]], 2) is WAL_RETAINED
    else:
        assert await writer.add("orders", [{"id": 2}, {"id": 3}]) is WAL_RETAINED
    assert not await writer.add("orders", [{"id": 4}, {"id": 5}])
    assert writer._buffer_rows == 3
    writer._metrics.recorder_wal_skipped_rows_total.labels.return_value.inc.assert_called_with(2)
    monkeypatch.setattr(writer, "_write_batch_sync", actual_write)
    assert await writer.flush()
    records = [
        json.loads(line) for path in sorted(tmp_path.glob("batch_*.jsonl")) for line in path.read_text().splitlines()
    ]
    assert [row["id"] for row in records if "id" in row] == [1, 2, 3]
    writer.stop()


@pytest.mark.asyncio
async def test_inflight_failed_batch_retries_before_new_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "3")
    writer = WALBatchWriter(str(tmp_path))
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    future = loop.create_future()
    original_executor = loop.run_in_executor

    def blocked_write(*_args):
        started.set()
        return future

    assert await writer.add("orders", [{"id": 1}])
    monkeypatch.setattr(loop, "run_in_executor", blocked_write)
    flush = asyncio.create_task(writer.flush())
    await asyncio.wait_for(started.wait(), 2)
    assert await writer.add("orders", [{"id": 2}])
    assert await writer.add("orders", [{"id": 3}])
    assert await writer.add("orders", [{"id": 4}])
    future.set_exception(OSError("transient"))
    assert not await flush
    monkeypatch.setattr(loop, "run_in_executor", original_executor)
    assert await writer.flush()
    records = [
        json.loads(line) for path in sorted(tmp_path.glob("batch_*.jsonl")) for line in path.read_text().splitlines()
    ]
    assert [row["id"] for row in records if "id" in row] == [1, 2, 3, 4]
    writer.stop()


@pytest.mark.asyncio
async def test_concurrent_flush_waits_for_inflight_batch_before_draining(tmp_path, monkeypatch):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    writer = WALBatchWriter(str(tmp_path))
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = loop.create_future()
    original_executor = loop.run_in_executor
    calls = 0

    def executor(*args):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            return release
        return original_executor(*args)

    monkeypatch.setattr(loop, "run_in_executor", executor)
    assert await writer.add("orders", [{"id": 1}])
    first = asyncio.create_task(writer.flush())
    await asyncio.wait_for(started.wait(), 2)
    assert await writer.add("orders", [{"id": 2}])
    second = asyncio.create_task(writer.flush())
    await asyncio.sleep(0)
    assert not second.done()
    release.set_result(None)
    assert await asyncio.wait_for(first, 2)
    assert await asyncio.wait_for(second, 2)
    assert writer._buffer_rows == 0
    writer.stop()


@pytest.mark.asyncio
async def test_failed_columnar_batch_retries_before_new_row_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    writer = WALBatchWriter(str(tmp_path))
    actual_write = writer._write_batch_sync
    assert await writer.add_columnar("orders", ["id"], [[1]], 1)
    monkeypatch.setattr(writer, "_write_batch_sync", MagicMock(side_effect=OSError("transient")))
    assert not await writer.flush()
    assert await writer.add("orders", [{"id": 2}]) is WAL_RETAINED
    monkeypatch.setattr(writer, "_write_batch_sync", actual_write)
    assert await writer.flush()
    records = [
        json.loads(line) for path in sorted(tmp_path.glob("batch_*.jsonl")) for line in path.read_text().splitlines()
    ]
    assert [row["id"] for row in records if "id" in row] == [1, 2]
    writer.stop()


@pytest.mark.asyncio
async def test_background_retry_accepts_new_rows_while_write_is_inflight(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "5")
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "3")
    writer = WALBatchWriter(str(tmp_path))
    actual_write = writer._write_batch_sync
    loop = asyncio.get_running_loop()
    retry_started = asyncio.Event()
    newer_written = asyncio.Event()
    release_retry = threading.Event()
    calls = 0

    def write(data, size, columnar):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("transient")
        if calls == 2:
            loop.call_soon_threadsafe(retry_started.set)
            if not release_retry.wait(timeout=2):
                raise TimeoutError("retry was not released")
        actual_write(data, size, columnar)
        if calls == 3:
            loop.call_soon_threadsafe(newer_written.set)

    monkeypatch.setattr(writer, "_write_batch_sync", write)
    try:
        assert await writer.add("orders", [{"id": 1}])
        await asyncio.wait_for(retry_started.wait(), 2)
        assert await asyncio.wait_for(writer.add("orders", [{"id": 2}]), 1) is WAL_RETAINED
        release_retry.set()
        await asyncio.wait_for(newer_written.wait(), 2)
        records = [
            json.loads(line)
            for path in sorted(tmp_path.glob("batch_*.jsonl"))
            for line in path.read_text().splitlines()
        ]
        assert [row["id"] for row in records if "id" in row] == [1, 2]
    finally:
        release_retry.set()
        writer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("columnar", [False, True])
async def test_partial_split_write_retry_does_not_duplicate_published_rows(tmp_path, monkeypatch, columnar):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    writer = WALBatchWriter(str(tmp_path))
    writer._file_max_bytes = 350
    real_link = os.link
    calls = 0

    def fail_second_publish(source, destination):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("transient publish failure")
        return real_link(source, destination)

    if columnar:
        assert await writer.add_columnar("orders", ["id"], [list(range(50))], 50)
    else:
        assert await writer.add("orders", [{"id": i} for i in range(50)])
    monkeypatch.setattr(os, "link", fail_second_publish)
    assert not await writer.flush()
    monkeypatch.setattr(os, "link", real_link)
    assert await writer.flush()
    records = [
        json.loads(line) for path in sorted(tmp_path.glob("batch_*.jsonl")) for line in path.read_text().splitlines()
    ]
    assert [row["id"] for row in records if "id" in row] == list(range(50))
    writer.stop()


@pytest.mark.asyncio
async def test_published_file_directory_fsync_failure_is_retried_without_duplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    writer = WALBatchWriter(str(tmp_path))
    real_fsync = writer._maybe_fsync_dir
    monkeypatch.setattr(writer, "_maybe_fsync_dir", MagicMock(side_effect=OSError("directory fsync")))
    assert await writer.add("orders", [{"id": 1}])
    assert not await writer.flush()
    assert writer._pending_dir_fsync
    assert writer._buffer_rows == 0
    monkeypatch.setattr(writer, "_maybe_fsync_dir", real_fsync)
    assert await writer.flush()
    assert not writer._pending_dir_fsync
    files = list(tmp_path.glob("batch_*.jsonl"))
    assert len(files) == 1
    assert [json.loads(line)["id"] for line in files[0].read_text().splitlines() if '"id"' in line] == [1]
    writer.stop()


@pytest.mark.asyncio
async def test_wal_first_reports_retained_row_as_accepted(tmp_path, monkeypatch):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "1")
    writer = WALBatchWriter(str(tmp_path))
    monkeypatch.setattr(writer, "_write_batch_sync", MagicMock(side_effect=OSError("transient")))
    disk = MagicMock()
    disk.get_level.return_value = DiskPressureLevel.OK
    wal_first = WALFirstWriter(writer, disk)
    assert await wal_first.write("orders", [{"id": 1}]) is WAL_RETAINED
    assert writer._buffer_rows == 1
    assert await wal_first.write("orders", [{"id": 2}]) is WAL_RETAINED
    assert writer._buffer_rows == 2
    monkeypatch.setattr(writer, "_write_batch_sync", lambda *args: None)
    writer.stop()


@pytest.mark.parametrize("strict_order", [False, True])
def test_archive_retry_after_cross_device_publish_skips_duplicate_insert(tmp_path, monkeypatch, strict_order):
    wal = tmp_path / "wal"
    archive = tmp_path / "archive"
    wal.mkdir()
    archive.mkdir()
    source = wal / "orders_123.jsonl"
    source.write_text('{"id":1}\n')
    destination = archive / source.name
    from hft_platform.recorder._loader_wal import _archive_without_overwrite

    real_link, real_unlink = os.link, os.unlink

    def link(src, dst):
        if src == str(source) and not destination.exists():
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
    svc = MagicMock()
    svc._claim_registry.try_claim.return_value = True
    svc._strict_order = strict_order
    svc._last_processed_ts = 124
    svc._manifest_enabled = False
    svc.archive_dir = str(archive)
    svc._loader_stats_lock = threading.Lock()
    assert process_single_file(svc, str(source), force=True)
    svc._insert_with_dedup.assert_not_called()
    svc._quarantine_corrupt_file.assert_not_called()
    assert not source.exists()
    assert destination.read_text() == '{"id":1}\n'
