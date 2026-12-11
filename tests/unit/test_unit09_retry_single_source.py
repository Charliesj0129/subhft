"""A failed WAL insert must leave only one independently replayable copy."""

import threading
from unittest.mock import MagicMock

import pytest

from hft_platform.recorder._loader_dlq import replay_dlq, write_to_dlq
from hft_platform.recorder._loader_wal import process_single_file


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("orders_123.jsonl", '{"id":1}\n'),
        ("batch_123_1.jsonl", '{"__wal_table__":"orders","__row_count__":1}\n{"id":1}\n'),
    ],
)
def test_wal_insert_failure_retry_does_not_leave_replayable_duplicate(tmp_path, filename, content):
    wal = tmp_path / "wal"
    archive = tmp_path / "archive"
    dlq = tmp_path / "dlq"
    wal.mkdir()
    archive.mkdir()
    source = wal / filename
    source.write_text(content)
    svc = MagicMock()
    svc._claim_registry.try_claim.return_value = True
    svc._strict_order = False
    svc._manifest_enabled = False
    svc._last_processed_ts = 0
    svc._processed_files_total = 0
    svc._loader_stats_lock = threading.Lock()
    svc.archive_dir = str(archive)
    svc.dlq_dir = str(dlq)
    svc.metrics = None
    svc._write_to_dlq.side_effect = lambda table, rows, error: write_to_dlq(svc, table, rows, error)
    svc._insert_with_dedup.side_effect = [False, True]

    assert not process_single_file(svc, str(source), force=True)
    assert source.exists()
    assert process_single_file(svc, str(source), force=True)
    result = replay_dlq(svc)
    assert result["replayed"] == 0
    svc.insert_batch.assert_not_called()
