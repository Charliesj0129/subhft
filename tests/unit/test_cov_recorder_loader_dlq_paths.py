"""DLQ write, integrity checks, replay and cleanup helpers: failures keep evidence and never lose rows."""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from hft_platform.core import timebase
from hft_platform.recorder import _loader_dlq as dlq
from hft_platform.recorder import _loader_wal as loader_wal

NOW = 2_000_000_000.0
DAY = 86400.0


def patched_module(module: Any, **overrides: Any) -> SimpleNamespace:
    return SimpleNamespace(**{**vars(module), **overrides})


def os_with(**overrides: Any) -> SimpleNamespace:
    return patched_module(os, **overrides)


def make_service(tmp_path, **overrides: Any) -> SimpleNamespace:
    root = tmp_path / "wal"
    for sub in ("", "archive", "dlq", "corrupt"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    fields: dict[str, Any] = {
        "wal_dir": str(root),
        "archive_dir": str(root / "archive"),
        "dlq_dir": str(root / "dlq"),
        "corrupt_dir": str(root / "corrupt"),
        "ch_client": MagicMock(),
        "metrics": None,
        "_dedup_enabled": False,
        "_dlq_cleanup_interval_s": 0.0,
        "_last_dlq_cleanup_ts": 0.0,
        "_last_corrupt_cleanup_ts": 0.0,
        "_last_archive_cleanup_ts": 0.0,
        "_last_wal_check_ts": 0.0,
        "_dlq_retention_days": 7,
        "_corrupt_retention_days": 30,
        "_archive_retention_days": 14,
        "_dlq_archive_path": str(root / "dlq_archive"),
        "_wal_check_interval_s": 0.0,
        "_wal_size_warning_mb": 100.0,
        "_wal_size_critical_mb": 500.0,
        "_eta_sample_last_ts": NOW - 10.0,
        "_eta_sample_last_processed": 0,
        "_processed_files_total": 0,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def put(directory: str, name: str, *, age_days: float = 0.0, size: int = 1) -> str:
    path = os.path.join(directory, name)
    with open(path, "wb") as handle:
        handle.write(b"x" * size)
    stamp = NOW - age_days * DAY
    os.utime(path, (stamp, stamp))
    return path


def events(logs: list[dict], level: str | None = None) -> list[str]:
    return [e["event"] for e in logs if level is None or e["log_level"] == level]


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    monkeypatch.setattr(timebase, "now_s", lambda: NOW)


def dlq_files(svc: SimpleNamespace) -> list[str]:
    return sorted(os.listdir(svc.dlq_dir))


class TestWriteToDlq:
    def test_a_temp_file_already_gone_is_not_an_error(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)
        real_unlink = os.unlink

        def unlink_then_vanish(path: str) -> None:
            real_unlink(path)
            raise FileNotFoundError(path)

        monkeypatch.setattr(dlq, "os", os_with(unlink=unlink_then_vanish))

        with capture_logs() as logs:
            dlq.write_to_dlq(svc, "market_data", [{"a": 1}], "ch down")

        assert [f for f in dlq_files(svc) if f.endswith(".jsonl")] != []
        assert events(logs, "warning") == ["Wrote failed batch to DLQ"]

    def test_a_temp_file_that_cannot_be_removed_is_reported_while_the_batch_is_kept(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)

        def deny(path: str) -> None:
            raise PermissionError("read-only dir")

        monkeypatch.setattr(dlq, "os", os_with(unlink=deny))

        with capture_logs() as logs:
            dlq.write_to_dlq(svc, "market_data", [{"a": 1}], "ch down")

        assert any(f.endswith(".jsonl") for f in dlq_files(svc))
        assert "Failed to remove temporary DLQ file" in events(logs, "warning")


class TestReadDlqRows:
    def write_lines(self, tmp_path, lines: list[str]) -> str:
        path = tmp_path / "market_data_1.jsonl"
        path.write_text("\n".join(lines) + "\n")
        return str(path)

    def test_blank_lines_between_rows_are_ignored(self, tmp_path):
        path = self.write_lines(tmp_path, ['{"a":1}', "", '{"a":2}'])

        assert dlq._read_dlq_rows(path) == [{"a": 1}, {"a": 2}]

    @pytest.mark.parametrize(
        "meta",
        [
            '{"_dlq_meta":true,"row_count":"1"}',
            '{"_dlq_meta":true,"row_count":-1}',
            '{"_dlq_meta":true}',
        ],
    )
    def test_a_marker_without_a_valid_row_count_is_refused(self, tmp_path, meta):
        path = self.write_lines(tmp_path, [meta, '{"a":1}'])

        with pytest.raises(ValueError, match="invalid DLQ metadata"):
            dlq._read_dlq_rows(path)

    def test_a_second_marker_is_refused(self, tmp_path):
        path = self.write_lines(tmp_path, ['{"_dlq_meta":true,"row_count":1}', '{"_dlq_meta":true,"row_count":1}'])

        with pytest.raises(ValueError, match="invalid DLQ metadata"):
            dlq._read_dlq_rows(path)

    def test_a_marker_that_is_not_literally_true_is_refused(self, tmp_path):
        path = self.write_lines(tmp_path, ['{"_dlq_meta":1,"row_count":1}', '{"a":1}'])

        with pytest.raises(ValueError, match="invalid DLQ metadata marker"):
            dlq._read_dlq_rows(path)


class TestReplayArchiveCollisions:
    def seed(self, svc: SimpleNamespace, rows: list[dict]) -> str:
        dlq.write_to_dlq(svc, "market_data", rows, "ch down")
        (name,) = [f for f in dlq_files(svc) if f.endswith(".jsonl")]
        return name

    def test_a_dry_run_counts_an_already_archived_file_without_moving_it(self, tmp_path):
        svc = make_service(tmp_path)
        name = self.seed(svc, [{"a": 1}])
        archived = os.path.join(svc.archive_dir, name)
        os.link(os.path.join(svc.dlq_dir, name), archived)

        result = dlq.replay_dlq(svc, dry_run=True)

        assert (result["replayed"], result["failed"]) == (1, 0)
        assert os.path.exists(os.path.join(svc.dlq_dir, name))

    def test_an_identical_archive_is_absorbed_and_the_source_removed(self, tmp_path):
        svc = make_service(tmp_path)
        name = self.seed(svc, [{"a": 1}])
        os.link(os.path.join(svc.dlq_dir, name), os.path.join(svc.archive_dir, name))

        result = dlq.replay_dlq(svc)

        assert (result["replayed"], result["failed"]) == (1, 0)
        assert not os.path.exists(os.path.join(svc.dlq_dir, name))
        svc.ch_client.insert.assert_not_called()

    def test_an_archive_that_cannot_absorb_the_source_fails_the_file_and_keeps_it(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)
        name = self.seed(svc, [{"a": 1}])
        os.link(os.path.join(svc.dlq_dir, name), os.path.join(svc.archive_dir, name))

        def refuse(source: str, destination: str) -> None:
            raise OSError("cross-device")

        monkeypatch.setattr(loader_wal, "_archive_without_overwrite", refuse)

        result = dlq.replay_dlq(svc)

        assert (result["replayed"], result["failed"], result["errors"]) == (0, 1, [name])
        assert os.path.exists(os.path.join(svc.dlq_dir, name))

    def test_an_unreadable_archive_is_treated_as_a_different_file(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)
        name = self.seed(svc, [{"a": 1}])
        put(svc.archive_dir, name)

        def unreadable(source: str, destination: str) -> bool:
            raise OSError("unreadable")

        monkeypatch.setattr(loader_wal, "_archive_contents_match", unreadable)

        with capture_logs() as logs:
            result = dlq.replay_dlq(svc)

        assert (result["replayed"], result["failed"]) == (0, 1)
        assert "DLQ archive destination exists; retaining source" in events(logs, "error")
        assert os.path.exists(os.path.join(svc.dlq_dir, name))

    def test_a_batch_without_rows_is_archived_unless_this_is_a_dry_run(self, tmp_path):
        svc = make_service(tmp_path)
        name = self.seed(svc, [])

        dry = dlq.replay_dlq(svc, dry_run=True)
        assert (dry["skipped"], dry["replayed"]) == (1, 0)
        assert os.path.exists(os.path.join(svc.dlq_dir, name))

        wet = dlq.replay_dlq(svc)
        assert (wet["skipped"], wet["replayed"]) == (1, 0)
        assert os.path.exists(os.path.join(svc.archive_dir, name))
        assert not os.path.exists(os.path.join(svc.dlq_dir, name))
        svc.ch_client.insert.assert_not_called()


class TestCleanupOldDlqFiles:
    def test_sub_directories_are_never_archived(self, tmp_path):
        svc = make_service(tmp_path)
        os.mkdir(os.path.join(svc.dlq_dir, "nested"))
        old = put(svc.dlq_dir, "market_data_1.jsonl", age_days=30)

        dlq.cleanup_old_dlq_files(svc)

        assert os.path.isdir(os.path.join(svc.dlq_dir, "nested"))
        assert os.path.exists(os.path.join(svc._dlq_archive_path, os.path.basename(old)))

    def test_an_existing_archive_copy_keeps_the_source_and_counts_it_as_retained(self, tmp_path):
        svc = make_service(tmp_path)
        old = put(svc.dlq_dir, "market_data_1.jsonl", age_days=30)
        os.makedirs(svc._dlq_archive_path)
        put(svc._dlq_archive_path, "market_data_1.jsonl")

        with capture_logs() as logs:
            dlq.cleanup_old_dlq_files(svc)

        assert os.path.exists(old)
        assert "DLQ archive destination exists; preserving source" in events(logs, "error")
        assert "Unreplayed DLQ files retained" in events(logs, "warning")

    def test_a_move_failure_is_logged_and_the_other_files_are_still_processed(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)
        first = put(svc.dlq_dir, "market_data_1.jsonl", age_days=30)
        second = put(svc.dlq_dir, "market_data_2.jsonl", age_days=30)
        real_move = dlq.shutil.move
        moves: list[str] = []

        def flaky(src: str, dst: str) -> Any:
            moves.append(src)
            if len(moves) == 1:
                raise OSError("disk error")
            return real_move(src, dst)

        monkeypatch.setattr(dlq, "shutil", SimpleNamespace(move=flaky))

        with capture_logs() as logs:
            dlq.cleanup_old_dlq_files(svc)

        assert len(moves) == 2
        assert events(logs, "warning").count("Failed to clean up DLQ file") == 1
        assert sum(os.path.exists(p) for p in (first, second)) == 1

    def test_a_listing_failure_is_reported_not_raised(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)

        def broken(path: str) -> list[str]:
            raise OSError("io error")

        monkeypatch.setattr(dlq, "os", os_with(listdir=broken))

        with capture_logs() as logs:
            dlq.cleanup_old_dlq_files(svc)

        assert events(logs, "warning") == ["DLQ cleanup failed"]


class TestCleanupOldCorruptFiles:
    def test_sub_directories_are_skipped_and_only_old_files_are_reported(self, tmp_path):
        svc = make_service(tmp_path)
        os.mkdir(os.path.join(svc.corrupt_dir, "nested"))
        old = put(svc.corrupt_dir, "bad_1.jsonl", age_days=90)
        put(svc.corrupt_dir, "bad_2.jsonl", age_days=1)

        with capture_logs() as logs:
            dlq.cleanup_old_corrupt_files(svc)

        assert os.path.exists(old)
        retained = [e for e in logs if e["event"] == "Corrupt files retained for recovery"]
        assert [e["retained"] for e in retained] == [1]

    def test_a_stat_failure_on_one_file_is_logged_and_the_scan_continues(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)
        put(svc.corrupt_dir, "bad_1.jsonl", age_days=90)
        real_getmtime = os.path.getmtime

        def boom(path: str) -> float:
            if path.endswith("bad_1.jsonl"):
                raise OSError("stale handle")
            return real_getmtime(path)

        put(svc.corrupt_dir, "bad_2.jsonl", age_days=90)
        monkeypatch.setattr(dlq, "os", os_with(path=patched_module(os.path, getmtime=boom)))

        with capture_logs() as logs:
            dlq.cleanup_old_corrupt_files(svc)

        assert events(logs, "warning").count("Failed to clean up corrupt file") == 1
        retained = [e for e in logs if e["event"] == "Corrupt files retained for recovery"]
        assert [e["retained"] for e in retained] == [1]

    def test_a_listing_failure_is_reported_not_raised(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)

        def broken(path: str) -> list[str]:
            raise OSError("io error")

        monkeypatch.setattr(dlq, "os", os_with(listdir=broken))

        with capture_logs() as logs:
            dlq.cleanup_old_corrupt_files(svc)

        assert events(logs, "warning") == ["Corrupt file cleanup failed"]


class TestCleanupOldArchiveFiles:
    def test_only_old_jsonl_files_are_deleted_and_directories_are_left(self, tmp_path):
        svc = make_service(tmp_path)
        os.mkdir(os.path.join(svc.archive_dir, "old_dir.jsonl"))
        old = put(svc.archive_dir, "a_1.jsonl", age_days=60)
        fresh = put(svc.archive_dir, "a_2.jsonl", age_days=1)
        other = put(svc.archive_dir, "notes.txt", age_days=60)

        dlq.cleanup_old_archive_files(svc)

        assert not os.path.exists(old)
        assert os.path.exists(fresh) and os.path.exists(other)
        assert os.path.isdir(os.path.join(svc.archive_dir, "old_dir.jsonl"))

    def test_a_delete_failure_is_logged_and_the_next_file_is_still_deleted(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)
        first = put(svc.archive_dir, "a_1.jsonl", age_days=60)
        second = put(svc.archive_dir, "a_2.jsonl", age_days=60)
        real_remove = os.remove

        def flaky(path: str) -> None:
            if path == first:
                raise PermissionError("locked")
            real_remove(path)

        monkeypatch.setattr(dlq, "os", os_with(remove=flaky))

        with capture_logs() as logs:
            dlq.cleanup_old_archive_files(svc)

        assert events(logs, "warning") == ["Failed to clean up archive WAL file"]
        assert os.path.exists(first)
        assert not os.path.exists(second)

    def test_a_listing_failure_is_reported_not_raised(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)

        def broken(path: str) -> list[str]:
            raise OSError("io error")

        monkeypatch.setattr(dlq, "os", os_with(listdir=broken))

        with capture_logs() as logs:
            dlq.cleanup_old_archive_files(svc)

        assert events(logs, "warning") == ["Archive file cleanup failed"]


class TestCheckWalAccumulation:
    def test_directories_named_like_wal_files_are_not_counted(self, tmp_path):
        svc = make_service(
            tmp_path,
            metrics=SimpleNamespace(
                **{
                    n: MagicMock()
                    for n in (
                        "wal_directory_size_bytes",
                        "wal_file_count",
                        "wal_oldest_file_age_seconds",
                        "wal_backlog_files",
                        "wal_replay_lag_seconds",
                        "wal_drain_eta_seconds",
                    )
                }
            ),
        )
        os.mkdir(os.path.join(svc.wal_dir, "fake_1.jsonl"))
        put(svc.wal_dir, "real_1.jsonl", size=10)

        dlq.check_wal_accumulation(svc)

        svc.metrics.wal_file_count.set.assert_called_once_with(1)
        svc.metrics.wal_directory_size_bytes.set.assert_called_once_with(10)

    def test_a_file_that_vanishes_during_the_scan_is_skipped(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)
        put(svc.wal_dir, "gone_1.jsonl", size=10)

        def vanished(path: str) -> Any:
            raise FileNotFoundError(path)

        monkeypatch.setattr(dlq, "os", os_with(stat=vanished))

        with capture_logs() as logs:
            dlq.check_wal_accumulation(svc)

        assert events(logs, "warning") == []

    def test_a_listing_failure_is_reported_not_raised(self, tmp_path, monkeypatch):
        svc = make_service(tmp_path)

        def broken(path: str) -> list[str]:
            raise OSError("io error")

        monkeypatch.setattr(dlq, "os", os_with(listdir=broken))

        with capture_logs() as logs:
            dlq.check_wal_accumulation(svc)

        assert events(logs, "warning") == ["WAL accumulation check failed"]


class TestQuarantine:
    def test_an_existing_quarantine_copy_keeps_the_source_in_place(self, tmp_path):
        svc = make_service(tmp_path)
        source = put(svc.wal_dir, "bad_1.jsonl")
        put(svc.corrupt_dir, "bad_1.jsonl")

        with capture_logs() as logs:
            dlq.quarantine_corrupt_file(svc, source, "bad_1.jsonl", "bad json")

        assert os.path.exists(source)
        assert events(logs, "error") == ["Quarantine destination exists; preserving source"]
