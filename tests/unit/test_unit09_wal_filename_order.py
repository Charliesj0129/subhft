"""The WAL loader must understand the filenames emitted by WALWriter."""

import threading
from unittest.mock import MagicMock

import pytest

from hft_platform.recorder._loader_wal import extract_file_ts, parse_table_from_filename, process_single_file
from hft_platform.recorder.wal import WALWriter


@pytest.mark.parametrize("table", ["orders", "trades", "audit.orders_log"])
@pytest.mark.parametrize("sequence", [0, 7])
def test_wal_writer_file_replays_with_strict_timestamp_order(tmp_path, table, sequence):
    wal = tmp_path / "wal"
    archive = tmp_path / "archive"
    archive.mkdir()
    writer = WALWriter(str(wal))
    timestamp = 1_775_792_429_113_485_521
    source = wal / f"{table}_{timestamp}_{sequence}.jsonl"
    writer._write_sync_atomic(str(source), [{"id": 7}])

    svc = MagicMock()
    svc._claim_registry.try_claim.return_value = True
    svc._strict_order = True
    svc._manifest_enabled = False
    svc._last_processed_ts = timestamp - 1
    svc._processed_files_total = 0
    svc._loader_stats_lock = threading.Lock()
    svc.archive_dir = str(archive)
    svc._insert_with_dedup.return_value = True

    assert extract_file_ts(source.name) == timestamp
    assert parse_table_from_filename(source.name) == table
    assert process_single_file(svc, str(source), force=True)
    svc._insert_with_dedup.assert_called_once_with(table, [{"id": 7}], source.name)
    svc._quarantine_corrupt_file.assert_not_called()
    assert (archive / source.name).exists()


@pytest.mark.parametrize(
    ("filename", "timestamp", "table"),
    [
        ("trades_1775792429113485521.jsonl", 1775792429113485521, "trades"),
        ("custom_2026_123.jsonl", 123, "custom_2026"),
        ("trades_1775792429113485521_3.jsonl", 1775792429113485521, "trades"),
    ],
)
def test_wal_filename_parsing_preserves_legacy_and_sequenced_names(filename, timestamp, table):
    assert extract_file_ts(filename) == timestamp
    assert parse_table_from_filename(filename) == table
