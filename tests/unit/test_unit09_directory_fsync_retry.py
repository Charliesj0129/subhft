"""A failed directory sync must not suppress the next sync attempt."""

from collections.abc import Iterator
from unittest.mock import patch

import pytest

from hft_platform.recorder.wal import WALBatchWriter, WALWriter
from tests.unit.wal_timer_guard import guard_wal_timer_threads


@pytest.fixture(autouse=True)
def _wal_timer_threads_end_with_the_test(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    yield from guard_wal_timer_threads(monkeypatch)


@pytest.mark.parametrize("batch", [False, True])
def test_directory_fsync_failure_retries_with_throttle(tmp_path, monkeypatch, batch):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "999999")
    writer = WALBatchWriter(str(tmp_path)) if batch else WALWriter(str(tmp_path))
    writer._dir_fsync_min_ms = 60000
    try:

        def sync_directory():
            if batch:
                writer._maybe_fsync_dir(str(tmp_path))
            else:
                writer._maybe_fsync_dir(str(tmp_path), writer="wal")

        with patch("hft_platform.recorder.wal.os.fsync", side_effect=[OSError("sync failed"), None]) as fsync:
            with pytest.raises(OSError, match="sync failed"):
                sync_directory()
            sync_directory()
            assert fsync.call_count == 2
    finally:
        if batch:
            writer.stop()


@pytest.mark.parametrize("batch", [False, True])
def test_directory_fsync_first_write_is_not_throttled(tmp_path, monkeypatch, batch):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "999999")
    writer = WALBatchWriter(str(tmp_path)) if batch else WALWriter(str(tmp_path))
    writer._dir_fsync_min_ms = 1e15
    try:
        with patch("hft_platform.recorder.wal.os.fsync") as fsync:
            if batch:
                writer._maybe_fsync_dir(str(tmp_path))
            else:
                writer._maybe_fsync_dir(str(tmp_path), writer="wal")
            fsync.assert_called_once()
    finally:
        if batch:
            writer.stop()
