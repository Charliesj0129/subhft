import asyncio
import hashlib
import json
import threading
from unittest.mock import MagicMock

import pytest

from hft_platform.recorder import _loader_dlq
from hft_platform.recorder._loader_ch import is_duplicate
from hft_platform.recorder._loader_dlq import cleanup_old_corrupt_files, cleanup_old_dlq_files, replay_dlq, write_to_dlq
from hft_platform.recorder._loader_wal import process_single_file
from hft_platform.recorder.wal import WAL_RETAINED, WALBatchWriter
from tests.unit.time_stub import sleepless_time


def test_wal_replay_partial_corruption_quarantines_entire_file(tmp_path):
    source = tmp_path / "orders_123.jsonl"
    content = '{"id":1}\n{bad json}\n{"id":2}\n'
    source.write_text(content)
    svc = MagicMock()
    svc._strict_order = False
    svc._claim_registry.try_claim.return_value = True

    assert process_single_file(svc, str(source), force=True) is False
    svc._insert_with_dedup.assert_not_called()
    svc._quarantine_corrupt_file.assert_called_once()
    assert source.read_text() == content


def test_wal_replay_invalid_utf8_quarantines_entire_file(tmp_path):
    source = tmp_path / "orders_123.jsonl"
    content = b'{"id":1}\n\xff\n'
    source.write_bytes(content)
    svc = MagicMock()
    svc._strict_order = False
    svc._claim_registry.try_claim.return_value = True

    assert process_single_file(svc, str(source), force=True) is False
    svc._insert_with_dedup.assert_not_called()
    svc._quarantine_corrupt_file.assert_called_once()
    assert source.read_bytes() == content


def test_wal_replay_empty_file_quarantines_possible_truncation(tmp_path):
    source = tmp_path / "orders_123.jsonl"
    source.write_bytes(b"")
    svc = MagicMock()
    svc._strict_order = False
    svc._claim_registry.try_claim.return_value = True

    assert process_single_file(svc, str(source), force=True) is False
    svc._insert_with_dedup.assert_not_called()
    svc._quarantine_corrupt_file.assert_called_once()
    assert source.exists()


def test_wal_replay_detects_truncated_versioned_batch(tmp_path):
    source = tmp_path / "batch_123_1.jsonl"
    content = '{"__wal_table__":"orders","__row_count__":2,"__wal_version__":2}\n{"id":1}\n'
    source.write_text(content)
    svc = MagicMock()
    svc._strict_order = False
    svc._claim_registry.try_claim.return_value = True

    assert process_single_file(svc, str(source), force=True) is False
    svc._insert_with_dedup.assert_not_called()
    svc._quarantine_corrupt_file.assert_called_once()
    assert source.read_text() == content


def test_wal_replay_detects_valid_json_content_corruption(tmp_path):
    source = tmp_path / "batch_123_1.jsonl"
    digest = hashlib.sha256(b'["orders",1]\n{"id":1}\n').hexdigest()
    header = {"__wal_table__": "orders", "__row_count__": 1, "__wal_version__": 2, "__sha256__": digest}
    content = json.dumps(header) + '\n{"id":2}\n'
    source.write_text(content)
    svc = MagicMock()
    svc._strict_order = False
    svc._claim_registry.try_claim.return_value = True

    assert process_single_file(svc, str(source), force=True) is False
    svc._insert_with_dedup.assert_not_called()
    svc._quarantine_corrupt_file.assert_called_once()
    assert source.read_text() == content


def test_wal_replay_detects_table_header_corruption(tmp_path):
    source = tmp_path / "batch_123_1.jsonl"
    digest = hashlib.sha256(b'["orders",1]\n{"id":1}\n').hexdigest()
    header = {"__wal_table__": "fills", "__row_count__": 1, "__wal_version__": 2, "__sha256__": digest}
    source.write_text(json.dumps(header) + '\n{"id":1}\n')
    svc = MagicMock()
    svc._strict_order = False
    svc._claim_registry.try_claim.return_value = True

    assert process_single_file(svc, str(source), force=True) is False
    svc._insert_with_dedup.assert_not_called()
    svc._quarantine_corrupt_file.assert_called_once()


def test_wal_replay_rejects_version_removed_from_later_section(tmp_path):
    source = tmp_path / "batch_123_1.jsonl"
    digest = hashlib.sha256(b'["orders",1]\n{"id":1}\n').hexdigest()
    first = {"__wal_table__": "orders", "__row_count__": 1, "__wal_version__": 2, "__sha256__": digest}
    second = {"__wal_table__": "fills", "__row_count__": 1}
    source.write_text(json.dumps(first) + '\n{"id":1}\n' + json.dumps(second) + '\n{"id":2}\n')
    svc = MagicMock()
    svc._strict_order = False
    svc._claim_registry.try_claim.return_value = True

    assert process_single_file(svc, str(source), force=True) is False
    svc._insert_with_dedup.assert_not_called()
    svc._quarantine_corrupt_file.assert_called_once()


def test_wal_replay_rejects_version_removed_from_single_section(tmp_path):
    source = tmp_path / "batch_123_1.jsonl"
    digest = hashlib.sha256(b'["orders",1]\n{"id":1}\n').hexdigest()
    header = {"__wal_table__": "orders", "__row_count__": 1, "__sha256__": digest}
    source.write_text(json.dumps(header) + '\n{"id":2}\n')
    svc = MagicMock()
    svc._strict_order = False
    svc._claim_registry.try_claim.return_value = True

    assert process_single_file(svc, str(source), force=True) is False
    svc._insert_with_dedup.assert_not_called()
    svc._quarantine_corrupt_file.assert_called_once()


def test_wal_replay_unknown_later_table_does_not_insert_earlier_section(tmp_path):
    source = tmp_path / "batch_123_1.jsonl"
    source.write_text(
        '{"__wal_table__":"orders","__row_count__":1}\n{"id":1}\n'
        '{"__wal_table__":"invalid","__row_count__":1}\n{"id":2}\n'
    )
    svc = MagicMock()
    svc._strict_order = False
    svc._claim_registry.try_claim.return_value = True
    svc._insert_with_dedup.return_value = True

    assert process_single_file(svc, str(source), force=True) is False
    svc._insert_with_dedup.assert_not_called()
    assert source.exists()


@pytest.mark.parametrize("change", ["first", "last", "reorder"])
def test_wal_replay_rejects_missing_or_reordered_sections(tmp_path, monkeypatch, change):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "1")
    writer = WALBatchWriter(str(tmp_path))
    writer._timer_running = False
    writer._timer_thread.join(timeout=1)
    assert not writer._timer_thread.is_alive()
    writer._metrics = None
    writer._write_batch_sync({"orders": [{"id": 1}], "fills": [{"id": 2}]}, 0)
    source = next(tmp_path.glob("*.jsonl"))
    lines = source.read_bytes().splitlines(keepends=True)
    assert len(lines) == 4
    if change == "first":
        damaged = lines[2:]
    elif change == "last":
        damaged = lines[:2]
    else:
        damaged = lines[2:] + lines[:2]
    source.write_bytes(b"".join(damaged))
    svc = MagicMock()
    svc._strict_order = False
    svc._claim_registry.try_claim.return_value = True

    assert process_single_file(svc, str(source), force=True) is False
    svc._insert_with_dedup.assert_not_called()
    svc._quarantine_corrupt_file.assert_called_once()


def test_wal_batch_split_headers_count_each_section(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "1")
    writer = WALBatchWriter(str(tmp_path))
    writer._file_max_bytes = 200
    rows = [{"id": i} for i in range(20)]
    try:
        writer._write_batch_sync({"orders": rows}, 0, {"fills": [(["id"], [[100, 101, 102]], 3)]})
    finally:
        writer.stop()

    files = sorted(tmp_path.glob("*.jsonl"))
    assert len(files) > 1
    recovered = {"orders": [], "fills": []}
    for path in files:
        lines = [json.loads(line) for line in path.read_text().splitlines()]
        header = None
        section = []
        for item in [*lines, {"__wal_table__": "end"}]:
            if "__wal_table__" in item:
                if header is not None:
                    assert header["__wal_version__"] == 2
                    assert header["__row_count__"] == len(section)
                    encoded = b"".join((json.dumps(row, separators=(",", ":")) + "\n").encode() for row in section)
                    prefix = json.dumps([header["__wal_table__"], len(section)], separators=(",", ":")) + "\n"
                    assert header["__sha256__"] == hashlib.sha256(prefix.encode() + encoded).hexdigest()
                    recovered[header["__wal_table__"]].extend(section)
                header, section = item, []
            else:
                section.append(item)
    assert recovered == {"orders": rows, "fills": [{"id": 100}, {"id": 101}, {"id": 102}]}
    archive = tmp_path / "archive"
    archive.mkdir()
    svc = MagicMock()
    svc._strict_order = False
    svc._manifest_enabled = False
    svc._claim_registry.try_claim.return_value = True
    svc._insert_with_dedup.return_value = True
    svc._last_processed_ts = 0
    svc._processed_files_total = 0
    svc._loader_stats_lock = threading.Lock()
    svc.archive_dir = str(archive)
    for path in files:
        assert process_single_file(svc, str(path), force=True) is True
    svc._quarantine_corrupt_file.assert_not_called()


def test_dlq_replay_partial_corruption_preserves_entire_file(tmp_path):
    dlq = tmp_path / "dlq"
    dlq.mkdir()
    source = dlq / "orders_123.jsonl"
    content = '{"_dlq_meta":true,"row_count":2}\n{"id":1}\n{bad json}\n'
    source.write_text(content)
    svc = MagicMock()
    svc.dlq_dir = str(dlq)
    svc.archive_dir = str(tmp_path / "archive")

    result = replay_dlq(svc)

    assert result["failed"] == 1
    assert result["replayed"] == 0
    svc.insert_batch.assert_not_called()
    assert source.read_text() == content


def test_dlq_replay_truncated_valid_json_preserves_entire_file(tmp_path):
    dlq = tmp_path / "dlq"
    dlq.mkdir()
    source = dlq / "orders_123.jsonl"
    content = '{"_dlq_meta":true,"row_count":2}\n{"id":1}\n'
    source.write_text(content)
    svc = MagicMock()
    svc.dlq_dir = str(dlq)
    svc.archive_dir = str(tmp_path / "archive")

    result = replay_dlq(svc)

    assert result["failed"] == 1
    svc.insert_batch.assert_not_called()
    assert source.read_text() == content


def test_dlq_replay_rejects_valid_json_content_corruption(tmp_path):
    dlq = tmp_path / "dlq"
    archive = tmp_path / "archive"
    archive.mkdir()
    svc = MagicMock()
    svc.dlq_dir = str(dlq)
    svc.archive_dir = str(archive)
    svc.metrics = None
    write_to_dlq(svc, "orders", [{"id": 1}], "failure")
    source = next(dlq.glob("*.jsonl"))
    source.write_text(source.read_text().replace('{"id":1}', '{"id":2}'))

    result = replay_dlq(svc)

    assert result["failed"] == 1
    svc.insert_batch.assert_not_called()
    assert source.exists()


def test_dlq_replay_rejects_filename_table_mismatch(tmp_path):
    dlq = tmp_path / "dlq"
    archive = tmp_path / "archive"
    archive.mkdir()
    svc = MagicMock()
    svc.dlq_dir = str(dlq)
    svc.archive_dir = str(archive)
    svc.metrics = None
    write_to_dlq(svc, "orders", [{"id": 1}], "failure")
    source = next(dlq.glob("*.jsonl"))
    source = source.rename(source.with_name(source.name.replace("orders_", "fills_", 1)))

    result = replay_dlq(svc)

    assert result["failed"] == 1
    svc.insert_batch.assert_not_called()
    assert source.exists()


@pytest.mark.parametrize("field", ["__dlq_version__", "version_bool", "table"])
def test_dlq_replay_rejects_corrupt_integrity_metadata(tmp_path, field):
    dlq = tmp_path / "dlq"
    archive = tmp_path / "archive"
    archive.mkdir()
    svc = MagicMock()
    svc.dlq_dir = str(dlq)
    svc.archive_dir = str(archive)
    svc.metrics = None
    write_to_dlq(svc, "orders", [{"id": 1}], "failure")
    source = next(dlq.glob("*.jsonl"))
    lines = source.read_text().splitlines()
    metadata = json.loads(lines[0])
    if field == "__dlq_version__":
        del metadata[field]
    elif field == "version_bool":
        metadata["__dlq_version__"] = True
    else:
        metadata[field] = "fills"
    source.write_text(json.dumps(metadata) + "\n" + "\n".join(lines[1:]) + "\n")

    result = replay_dlq(svc)

    assert result["failed"] == 1
    svc.insert_batch.assert_not_called()
    assert source.exists()


def test_dlq_replay_empty_file_preserves_possible_truncation(tmp_path):
    dlq = tmp_path / "dlq"
    dlq.mkdir()
    source = dlq / "orders_123.jsonl"
    source.write_bytes(b"")
    svc = MagicMock()
    svc.dlq_dir = str(dlq)
    svc.archive_dir = str(tmp_path / "archive")
    (tmp_path / "archive").mkdir()

    result = replay_dlq(svc)

    assert result["failed"] == 1
    svc.insert_batch.assert_not_called()
    assert source.exists()


def test_dlq_cleanup_without_archive_preserves_unreplayed_file(tmp_path):
    source = tmp_path / "orders_123.jsonl"
    source.write_text('{"id":1}\n')
    svc = MagicMock()
    svc.dlq_dir = str(tmp_path)
    svc._last_dlq_cleanup_ts = 0
    svc._dlq_cleanup_interval_s = 0
    svc._dlq_retention_days = 0
    svc._dlq_archive_path = None

    cleanup_old_dlq_files(svc)

    assert source.read_text() == '{"id":1}\n'


def test_dlq_writes_same_timestamp_preserve_both_batches(tmp_path, monkeypatch):
    svc = MagicMock()
    svc.dlq_dir = str(tmp_path)
    svc.metrics = None
    monkeypatch.setattr("hft_platform.recorder._loader_dlq.timebase.now_ns", lambda: 123)

    write_to_dlq(svc, "orders", [{"id": 1}], "failure")
    write_to_dlq(svc, "orders", [{"id": 2}], "failure")

    files = list(tmp_path.glob("*.jsonl"))
    assert len(files) == 2
    assert sorted(json.loads(path.read_text().splitlines()[1])["id"] for path in files) == [1, 2]


def test_dlq_writer_publishes_only_after_complete_write(tmp_path, monkeypatch):
    svc = MagicMock()
    svc.dlq_dir = str(tmp_path)
    svc.metrics = None
    original_dumps = _loader_dlq._dumps

    def observe_serialization(value):
        if value == {"id": 1}:
            assert not list(tmp_path.glob("*.jsonl"))
        return original_dumps(value)

    monkeypatch.setattr(_loader_dlq, "_dumps", observe_serialization)
    write_to_dlq(svc, "orders", [{"id": 1}], "failure")

    assert len(list(tmp_path.glob("*.jsonl"))) == 1
    assert not list(tmp_path.glob("*.tmp"))


def test_dlq_unique_filename_replays_original_batch(tmp_path):
    dlq = tmp_path / "dlq"
    archive = tmp_path / "archive"
    dlq.mkdir()
    archive.mkdir()
    svc = MagicMock()
    svc.dlq_dir = str(dlq)
    svc.archive_dir = str(archive)
    svc.metrics = None
    svc.insert_batch.return_value = True
    svc._is_duplicate.return_value = False
    rows = [{"id": 1}, {"id": 2}]
    write_to_dlq(svc, "orders", rows, "failure")

    result = replay_dlq(svc)

    assert result["replayed"] == 1
    svc.insert_batch.assert_called_once_with("orders", rows)
    assert len(list(archive.glob("*.jsonl"))) == 1


def test_corrupt_cleanup_preserves_quarantined_file(tmp_path):
    source = tmp_path / "orders_123.jsonl"
    source.write_text('{"id":1}\n{bad json}\n')
    svc = MagicMock()
    svc.corrupt_dir = str(tmp_path)
    svc._last_corrupt_cleanup_ts = 0
    svc._dlq_cleanup_interval_s = 0
    svc._corrupt_retention_days = 0

    cleanup_old_corrupt_files(svc)

    assert source.read_text() == '{"id":1}\n{bad json}\n'


def test_wal_dedup_query_failure_refuses_to_assume_unseen():
    svc = MagicMock()
    svc.ch_client.command.side_effect = OSError("database unavailable")

    with pytest.raises(ConnectionError):
        is_duplicate(svc, "orders", "hash")


def test_wal_timer_repeated_failure_retains_buffer(monkeypatch):
    writer = WALBatchWriter.__new__(WALBatchWriter)
    writer._timer_running = True
    writer._batch_interval_ms = 1
    writer._last_flush_ts = 0
    writer._lock = threading.Lock()
    writer._buffer = {"orders": [{"id": 1}]}
    writer._columnar_buffer = {}
    writer._buffer_rows = 1
    writer._buffer_bytes = 96
    writer._merge_back_consecutive_failures = 2
    writer._merge_back_max_failures = 3
    writer._failure_generation = 0
    writer._timer_failure_callback = None
    writer._timer_success_callback = None
    writer._metrics = None

    def fail_write(*_args):
        writer._timer_running = False
        raise OSError("disk failure")

    writer._write_batch_sync = fail_write
    monkeypatch.setattr("hft_platform.recorder.wal.time", sleepless_time(return_value=None))
    writer._flush_timer_loop()

    assert writer._buffer_rows == 1
    assert writer._buffer == {"orders": [{"id": 1}]}
    assert writer._admission_stopped is True


@pytest.mark.asyncio
async def test_wal_admission_recovers_after_successful_flush(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "1")
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "3")
    writer = WALBatchWriter(str(tmp_path))
    writer._timer_running = False
    writer._timer_thread.join(timeout=1)
    assert not writer._timer_thread.is_alive()
    writer._metrics = MagicMock()

    async def run_inline(_executor, fn, *args):
        return fn(*args)

    monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", run_inline)
    try:
        assert await writer.add("orders", [{"id": 1}]) is True
        writer._admission_stopped = True
        writer._write_failing = True
        writer._failure_max_rows = 3
        assert await writer.add("orders", [{"id": 2}]) is WAL_RETAINED
        assert await writer.add_columnar("orders", ["id"], [[3]], 1) is WAL_RETAINED
        assert await writer.add("orders", [{"id": 5}]) is False
        assert writer._buffer_rows == 3
        assert await writer.flush() is True
        assert await writer.add("orders", [{"id": 4}]) is True
        writer._metrics.recorder_wal_skipped_rows_total.labels.assert_called_with(
            writer="wal_batch", table="orders", reason="write_failure"
        )
    finally:
        writer.stop()


@pytest.mark.asyncio
async def test_wal_flush_does_not_clear_a_newer_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "1")
    writer = WALBatchWriter(str(tmp_path))
    writer._timer_running = False
    writer._timer_thread.join(timeout=1)
    assert not writer._timer_thread.is_alive()
    writer._metrics = None

    async def complete_with_newer_failure(_executor, fn, *args):
        fn(*args)
        with writer._lock:
            writer._failure_generation += 1
            writer._admission_stopped = True
            writer._write_failing = True

    monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", complete_with_newer_failure)
    try:
        assert await writer.add("orders", [{"id": 1}]) is True
        assert await writer.flush() is True
        assert writer._admission_stopped is True
        assert writer._write_failing is True
        assert await writer.add("orders", [{"id": 2}]) is WAL_RETAINED
    finally:
        writer.stop()


@pytest.mark.asyncio
async def test_wal_flush_failure_retains_rows_and_accepts_until_full(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "1")
    writer = WALBatchWriter(str(tmp_path))
    writer._timer_running = False
    writer._timer_thread.join(timeout=1)
    assert not writer._timer_thread.is_alive()
    writer._metrics = None

    async def fail_executor(_executor, _fn, *_args):
        raise OSError("disk failure")

    monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", fail_executor)
    try:
        assert await writer.add("orders", [{"id": 1}]) is True
        assert await writer.flush() is False
        assert writer._buffer == {"orders": [{"id": 1}]}
        assert writer._admission_stopped is True
        assert writer._last_flush_ts == 0.0
        assert await writer.add("orders", [{"id": 2}]) is WAL_RETAINED
        assert writer._buffer_rows == 2
    finally:
        writer.stop()
