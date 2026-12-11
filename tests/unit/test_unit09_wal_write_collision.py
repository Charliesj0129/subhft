import itertools

import pytest

from hft_platform.recorder import wal
from hft_platform.recorder.wal import WALBatchWriter, WALWriter


def test_wal_single_write_collision_preserves_existing_file(tmp_path):
    destination = tmp_path / "orders_123_0.jsonl"
    destination.write_bytes(b"original\n")
    writer = WALWriter(str(tmp_path))

    with pytest.raises(FileExistsError):
        writer._write_sync_atomic(str(destination), [{"id": 2}])
    assert destination.read_bytes() == b"original\n"
    assert not list(tmp_path.glob("*.tmp"))


def test_wal_batch_write_collision_preserves_existing_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "1")
    monkeypatch.setattr(wal.timebase, "now_ns", lambda: 123)
    monkeypatch.setattr(wal, "_file_seq", itertools.count())
    destination = tmp_path / "batch_123_0.jsonl"
    destination.write_bytes(b"original\n")
    writer = WALBatchWriter(str(tmp_path))
    writer._timer_running = False
    writer._timer_thread.join(timeout=1)
    assert not writer._timer_thread.is_alive()

    with pytest.raises(FileExistsError):
        writer._write_batch_sync({"orders": [{"id": 2}]}, 0)
    assert destination.read_bytes() == b"original\n"
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.asyncio
async def test_wal_batch_collision_retains_new_rows_for_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "1")
    monkeypatch.setattr(wal.timebase, "now_ns", lambda: 123)
    monkeypatch.setattr(wal, "_file_seq", itertools.count())
    destination = tmp_path / "batch_123_0.jsonl"
    destination.write_bytes(b"original\n")
    writer = WALBatchWriter(str(tmp_path))
    writer._timer_running = False
    writer._timer_thread.join(timeout=1)
    assert not writer._timer_thread.is_alive()
    assert await writer.add("orders", [{"id": 2}])

    assert not await writer.flush()
    assert writer._buffer == {"orders": [{"id": 2}]}
    assert destination.read_bytes() == b"original\n"
    assert await writer.flush()
    assert len(list(tmp_path.glob("batch_*.jsonl"))) == 2
