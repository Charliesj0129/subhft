import json
import os
from unittest.mock import MagicMock

import pytest

from hft_platform.recorder._loader_wal import extract_file_ts, process_single_file
from hft_platform.recorder.batcher import Batcher


def test_emergency_wal_same_timestamp_preserves_both_batches(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_DIR", str(tmp_path))
    monkeypatch.setattr("hft_platform.recorder.batcher.timebase.now_ns", lambda: 123)
    batcher = Batcher(table_name="orders", writer=None)
    batcher._active.append_row({"id": 1})
    assert batcher._wal_emergency_dump(batcher._active)
    batcher._active.clear()
    batcher._active.append_row({"id": 2})
    assert batcher._wal_emergency_dump(batcher._active)
    files = list(tmp_path.glob("*.jsonl"))
    assert len(files) == 2
    assert {json.loads(path.read_text().splitlines()[1])["id"] for path in files} == {1, 2}
    assert all(extract_file_ts(path.name) == 123 for path in files)


def test_emergency_wal_serialization_failure_does_not_publish_partial_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_DIR", str(tmp_path))
    batcher = Batcher(table_name="orders", writer=None)
    batcher._active.append_row({"id": 1})
    batcher._active.append_row({"id": object()})
    assert not batcher._wal_emergency_dump(batcher._active)
    assert not list(tmp_path.glob("*.jsonl"))


def test_emergency_wal_changed_row_is_quarantined(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_DIR", str(tmp_path))
    batcher = Batcher(table_name="orders", writer=None)
    batcher._active.append_row({"id": 1})
    assert batcher._wal_emergency_dump(batcher._active)
    source = next(tmp_path.glob("*.jsonl"))
    lines = source.read_text().splitlines()
    source.write_text(lines[0] + '\n{"id":2}\n')
    svc = MagicMock()
    svc._strict_order = False
    svc._claim_registry.try_claim.return_value = True
    assert process_single_file(svc, str(source), force=True) is False
    svc._insert_with_dedup.assert_not_called()
    svc._quarantine_corrupt_file.assert_called_once()


@pytest.mark.parametrize("failed_sync", [1, 2])
def test_emergency_wal_fsync_failure_is_reported(tmp_path, monkeypatch, failed_sync):
    monkeypatch.setenv("HFT_WAL_DIR", str(tmp_path))
    batcher = Batcher(table_name="orders", writer=None)
    batcher._active.append_row({"id": 1})
    real_fsync = os.fsync
    calls = 0

    def fail_selected_sync(fd):
        nonlocal calls
        calls += 1
        if calls == failed_sync:
            raise OSError("injected fsync failure")
        real_fsync(fd)

    monkeypatch.setattr("hft_platform.recorder.batcher.os.fsync", fail_selected_sync)
    assert not batcher._wal_emergency_dump(batcher._active)
    assert calls == failed_sync
    assert len(list(tmp_path.glob("*.jsonl"))) == failed_sync - 1
    assert not list(tmp_path.glob("*.tmp"))
