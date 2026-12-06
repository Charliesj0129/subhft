"""Do not overwrite earlier WAL evidence when archiving a later file."""

import errno
import os
import threading
from unittest.mock import MagicMock

import pytest

from hft_platform.recorder._loader_dlq import replay_dlq
from hft_platform.recorder._loader_wal import _archive_without_overwrite, process_single_file


def test_wal_archive_collision_preserves_both_files(tmp_path):
    wal = tmp_path / "wal"
    archive = tmp_path / "archive"
    wal.mkdir()
    archive.mkdir()
    source = wal / "orders_123.jsonl"
    destination = archive / source.name
    source.write_text('{"id":2}\n')
    destination.write_text('{"id":1}\n')
    svc = MagicMock()
    svc._claim_registry.try_claim.return_value = True
    svc._strict_order = False
    svc._manifest_enabled = False
    svc._last_processed_ts = 0
    svc._processed_files_total = 0
    svc._loader_stats_lock = threading.Lock()
    svc.archive_dir = str(archive)
    svc._insert_with_dedup.return_value = True

    assert not process_single_file(svc, str(source), force=True)
    assert source.read_text() == '{"id":2}\n'
    assert destination.read_text() == '{"id":1}\n'
    svc._insert_with_dedup.assert_not_called()
    svc._claim_registry.release_claim.assert_called_once()


def test_archive_cross_filesystem_copies_before_removing_source(tmp_path, monkeypatch):
    source = tmp_path / "source"
    destination = tmp_path / "archive" / "destination"
    destination.parent.mkdir()
    source.write_bytes(b"record\n")
    real_link = os.link

    def link_with_cross_device(src, dst):
        if src == str(source):
            raise OSError(errno.EXDEV, "cross-device link")
        real_link(src, dst)

    monkeypatch.setattr(os, "link", link_with_cross_device)
    _archive_without_overwrite(str(source), str(destination))
    assert destination.read_bytes() == b"record\n"
    assert not source.exists()
    assert list(destination.parent.iterdir()) == [destination]


def test_archive_directory_fsync_failure_retains_source(tmp_path, monkeypatch):
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.write_bytes(b"record\n")

    def fail_fsync(_fd):
        raise OSError("fsync failed")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with pytest.raises(OSError, match="fsync failed"):
        _archive_without_overwrite(str(source), str(destination))
    assert source.read_bytes() == b"record\n"
    assert destination.read_bytes() == b"record\n"


def test_archive_atomic_collision_retains_both_files(tmp_path):
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.write_bytes(b"new\n")
    destination.write_bytes(b"old\n")

    with pytest.raises(FileExistsError):
        _archive_without_overwrite(str(source), str(destination))
    assert source.read_bytes() == b"new\n"
    assert destination.read_bytes() == b"old\n"


def test_dlq_archive_collision_preserves_files_before_insert(tmp_path):
    dlq = tmp_path / "dlq"
    archive = tmp_path / "archive"
    dlq.mkdir()
    archive.mkdir()
    source = dlq / "orders_123.jsonl"
    destination = archive / source.name
    source.write_text('{"id":2}\n')
    destination.write_text('{"id":1}\n')
    svc = MagicMock()
    svc.dlq_dir = str(dlq)
    svc.archive_dir = str(archive)

    result = replay_dlq(svc)
    assert result["failed"] == 1
    svc.insert_batch.assert_not_called()
    assert source.read_text() == '{"id":2}\n'
    assert destination.read_text() == '{"id":1}\n'
