"""A damaged batch file must not be treated as an unframed single-table WAL."""

from unittest.mock import MagicMock

import pytest

from hft_platform.recorder._loader_wal import process_single_file


@pytest.mark.parametrize("filename", ["batch_123_1.jsonl", "emergency_123.jsonl"])
def test_batch_replay_missing_header_quarantines_before_insert(tmp_path, filename) -> None:
    source = tmp_path / filename
    source.write_text('{"id":1}\n')
    svc = MagicMock()
    svc._strict_order = False
    svc._manifest_enabled = False
    svc._claim_registry.try_claim.return_value = True
    svc._insert_with_dedup.return_value = True
    svc._last_processed_ts = 0
    svc._processed_files_total = 0
    archive = tmp_path / "archive"
    archive.mkdir()
    svc.archive_dir = str(archive)

    assert process_single_file(svc, str(source), force=True) is False
    svc._insert_with_dedup.assert_not_called()
    svc._quarantine_corrupt_file.assert_called_once()
    assert source.exists()


@pytest.mark.parametrize("table", ["null", '""', "123"])
def test_batch_replay_invalid_table_header_quarantines_before_insert(tmp_path, table) -> None:
    source = tmp_path / "batch_123_1.jsonl"
    source.write_text('{"__wal_table__":' + table + ',"__row_count__":1}\n{"id":1}\n')
    svc = MagicMock()
    svc._strict_order = False
    svc._manifest_enabled = False
    svc._claim_registry.try_claim.return_value = True
    svc._insert_with_dedup.return_value = True
    svc._last_processed_ts = 0
    svc._processed_files_total = 0
    archive = tmp_path / "archive"
    archive.mkdir()
    svc.archive_dir = str(archive)

    assert process_single_file(svc, str(source), force=True) is False
    svc._insert_with_dedup.assert_not_called()
    svc._quarantine_corrupt_file.assert_called_once()
    assert source.exists()
