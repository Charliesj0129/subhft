"""Retention, accumulation and tiered-scan paths of the standalone loader cleanup helpers."""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from hft_platform.core import timebase
from hft_platform.recorder import _loader_cleanup as cleanup
from hft_platform.recorder.loader import WALLoaderService

NOW = 2_000_000_000.0
DAY = 86400.0
MB = 1024 * 1024


class Gauge:
    """A Prometheus gauge double that remembers every value set, keyed by its labels."""

    def __init__(self) -> None:
        self.values: dict[tuple[tuple[str, str], ...], float] = {}
        self.last: float | None = None

    def labels(self, **labels: str) -> "Gauge":
        child = Gauge()
        key = tuple(sorted(labels.items()))
        self.values[key] = 0.0
        child.values = self.values
        child._key = key
        return child

    def set(self, value: float) -> None:
        self.last = value
        key = getattr(self, "_key", None)
        if key is not None:
            self.values[key] = value


def make_metrics() -> SimpleNamespace:
    names = (
        "wal_directory_bytes",
        "wal_file_count_tiered",
        "wal_directory_size_bytes",
        "wal_file_count",
        "wal_oldest_file_age_seconds",
        "wal_backlog_files",
        "wal_replay_lag_seconds",
        "wal_drain_eta_seconds",
    )
    return SimpleNamespace(**{name: Gauge() for name in names})


def make_loader(tmp_path, **overrides: Any) -> SimpleNamespace:
    wal_dir = tmp_path / "wal"
    for sub in ("", "archive", "dlq", "corrupt"):
        (wal_dir / sub).mkdir(parents=True, exist_ok=True)
    fields: dict[str, Any] = {
        "wal_dir": str(wal_dir),
        "archive_dir": str(wal_dir / "archive"),
        "dlq_dir": str(wal_dir / "dlq"),
        "corrupt_dir": str(wal_dir / "corrupt"),
        "_dlq_cleanup_interval_s": 3600.0,
        "_last_corrupt_cleanup_ts": 0.0,
        "_last_archive_cleanup_ts": 0.0,
        "_corrupt_retention_days": 30,
        "_archive_retention_days": 14,
        "_last_wal_check_ts": 0.0,
        "_wal_check_interval_s": 60.0,
        "_wal_size_warning_mb": 100.0,
        "_wal_size_critical_mb": 500.0,
        "_eta_sample_last_ts": NOW - 10.0,
        "_eta_sample_last_processed": 0,
        "_processed_files_total": 0,
        "metrics": None,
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


def warnings_of(logs: list[dict]) -> list[str]:
    return [entry["event"] for entry in logs if entry["log_level"] == "warning"]


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    monkeypatch.setattr(timebase, "now_s", lambda: NOW)


class TestCorruptCleanup:
    def test_inside_the_interval_it_neither_scans_nor_moves_the_stamp(self, tmp_path):
        loader = make_loader(tmp_path, _last_corrupt_cleanup_ts=NOW - 10.0)
        stale = put(loader.corrupt_dir, "bad.jsonl", age_days=90)

        cleanup._cleanup_old_corrupt_files(loader)

        assert os.path.exists(stale)
        assert loader._last_corrupt_cleanup_ts == NOW - 10.0

    def test_missing_directory_stamps_the_run_and_returns(self, tmp_path):
        loader = make_loader(tmp_path)
        os.rmdir(loader.corrupt_dir)

        with capture_logs() as logs:
            cleanup._cleanup_old_corrupt_files(loader)

        assert loader._last_corrupt_cleanup_ts == NOW
        assert logs == []

    def test_only_files_past_retention_are_deleted_and_reported(self, tmp_path):
        loader = make_loader(tmp_path)
        stale = put(loader.corrupt_dir, "stale.jsonl", age_days=31)
        fresh = put(loader.corrupt_dir, "fresh.jsonl", age_days=29)
        nested = os.path.join(loader.corrupt_dir, "nested")
        os.mkdir(nested)

        with capture_logs() as logs:
            cleanup._cleanup_old_corrupt_files(loader)

        assert not os.path.exists(stale)
        assert os.path.exists(fresh)
        assert os.path.isdir(nested)
        done = [entry for entry in logs if entry["event"] == "Corrupt file cleanup completed"]
        assert [(entry["deleted"], entry["retention_days"]) for entry in done] == [(1, 30)]

    def test_nothing_expired_logs_no_completion(self, tmp_path):
        loader = make_loader(tmp_path)
        fresh = put(loader.corrupt_dir, "fresh.jsonl", age_days=1)

        with capture_logs() as logs:
            cleanup._cleanup_old_corrupt_files(loader)

        assert os.path.exists(fresh)
        assert logs == []

    def test_one_undeletable_file_does_not_stop_the_sweep(self, tmp_path, monkeypatch):
        loader = make_loader(tmp_path)
        locked = put(loader.corrupt_dir, "locked.jsonl", age_days=60)
        other = put(loader.corrupt_dir, "other.jsonl", age_days=60)
        real_remove = os.remove

        def remove(path: str) -> None:
            if path == locked:
                raise PermissionError("read-only")
            real_remove(path)

        monkeypatch.setattr(cleanup.os, "remove", remove)

        with capture_logs() as logs:
            cleanup._cleanup_old_corrupt_files(loader)

        assert os.path.exists(locked)
        assert not os.path.exists(other)
        failed = [entry for entry in logs if entry["event"] == "Failed to clean up corrupt file"]
        assert [(entry["file"], entry["error"]) for entry in failed] == [("locked.jsonl", "read-only")]
        done = [entry for entry in logs if entry["event"] == "Corrupt file cleanup completed"]
        assert [entry["deleted"] for entry in done] == [1]

    def test_unreadable_directory_is_reported_not_raised(self, tmp_path, monkeypatch):
        loader = make_loader(tmp_path)

        def boom(path: str) -> list[str]:
            raise OSError("io error")

        monkeypatch.setattr(cleanup.os, "listdir", boom)

        with capture_logs() as logs:
            cleanup._cleanup_old_corrupt_files(loader)

        failed = [entry for entry in logs if entry["event"] == "Corrupt file cleanup failed"]
        assert [entry["error"] for entry in failed] == ["io error"]


class TestArchiveCleanup:
    def test_inside_the_interval_it_neither_scans_nor_moves_the_stamp(self, tmp_path):
        loader = make_loader(tmp_path, _last_archive_cleanup_ts=NOW - 5.0)
        stale = put(loader.archive_dir, "old.jsonl", age_days=90)

        cleanup._cleanup_old_archive_files(loader)

        assert os.path.exists(stale)
        assert loader._last_archive_cleanup_ts == NOW - 5.0

    def test_missing_directory_stamps_the_run_and_returns(self, tmp_path):
        loader = make_loader(tmp_path)
        os.rmdir(loader.archive_dir)

        with capture_logs() as logs:
            cleanup._cleanup_old_archive_files(loader)

        assert loader._last_archive_cleanup_ts == NOW
        assert logs == []

    def test_only_expired_jsonl_files_are_removed(self, tmp_path):
        loader = make_loader(tmp_path)
        stale = put(loader.archive_dir, "tick_1.jsonl", age_days=15)
        fresh = put(loader.archive_dir, "tick_2.jsonl", age_days=13)
        other_type = put(loader.archive_dir, "notes.txt", age_days=400)
        directory = os.path.join(loader.archive_dir, "old.jsonl")
        os.mkdir(directory)

        with capture_logs() as logs:
            cleanup._cleanup_old_archive_files(loader)

        assert not os.path.exists(stale)
        assert os.path.exists(fresh)
        assert os.path.exists(other_type)
        assert os.path.isdir(directory)
        done = [entry for entry in logs if entry["event"] == "Archive file cleanup completed"]
        assert [(entry["deleted"], entry["retention_days"]) for entry in done] == [(1, 14)]

    def test_nothing_expired_logs_no_completion(self, tmp_path):
        loader = make_loader(tmp_path)
        fresh = put(loader.archive_dir, "tick_1.jsonl", age_days=2)

        with capture_logs() as logs:
            cleanup._cleanup_old_archive_files(loader)

        assert os.path.exists(fresh)
        assert logs == []

    def test_one_undeletable_file_does_not_stop_the_sweep(self, tmp_path, monkeypatch):
        loader = make_loader(tmp_path)
        locked = put(loader.archive_dir, "locked.jsonl", age_days=60)
        other = put(loader.archive_dir, "other.jsonl", age_days=60)
        real_remove = os.remove

        def remove(path: str) -> None:
            if path == locked:
                raise PermissionError("busy")
            real_remove(path)

        monkeypatch.setattr(cleanup.os, "remove", remove)

        with capture_logs() as logs:
            cleanup._cleanup_old_archive_files(loader)

        assert os.path.exists(locked)
        assert not os.path.exists(other)
        failed = [entry for entry in logs if entry["event"] == "Failed to clean up archive WAL file"]
        assert [(entry["file"], entry["error"]) for entry in failed] == [("locked.jsonl", "busy")]

    def test_unreadable_directory_is_reported_not_raised(self, tmp_path, monkeypatch):
        loader = make_loader(tmp_path)

        def boom(path: str) -> list[str]:
            raise OSError("gone")

        monkeypatch.setattr(cleanup.os, "listdir", boom)

        with capture_logs() as logs:
            cleanup._cleanup_old_archive_files(loader)

        failed = [entry for entry in logs if entry["event"] == "Archive file cleanup failed"]
        assert [entry["error"] for entry in failed] == ["gone"]


class TestScanDirJsonl:
    def test_a_directory_named_like_a_wal_file_is_not_counted(self, tmp_path):
        os.mkdir(tmp_path / "fake.jsonl")
        put(str(tmp_path), "real.jsonl", size=7)

        size, count, oldest = cleanup._scan_dir_jsonl(str(tmp_path), NOW)

        assert (size, count) == (7, 1)

    def test_oldest_mtime_is_the_minimum_over_the_files(self, tmp_path):
        put(str(tmp_path), "a.jsonl", age_days=3, size=2)
        put(str(tmp_path), "b.jsonl", age_days=1, size=3)

        size, count, oldest = cleanup._scan_dir_jsonl(str(tmp_path), NOW)

        assert (size, count) == (5, 2)
        assert oldest == NOW - 3 * DAY

    def test_a_file_that_vanishes_between_listing_and_stat_is_skipped(self, tmp_path, monkeypatch):
        gone = put(str(tmp_path), "gone.jsonl", size=4)
        kept = put(str(tmp_path), "kept.jsonl", size=6)
        real_stat = os.stat
        seen: list[str] = []

        def stat(path: str, *args: Any, **kwargs: Any):
            if path == gone:
                seen.append(path)
                if len(seen) > 1:
                    raise FileNotFoundError(path)
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(cleanup.os, "stat", stat)

        size, count, oldest = cleanup._scan_dir_jsonl(str(tmp_path), NOW)

        assert (size, count) == (6, 1)
        assert os.path.exists(kept)

    def test_a_directory_that_disappears_mid_scan_yields_an_empty_tier(self, tmp_path, monkeypatch):
        def boom(path: str) -> list[str]:
            raise FileNotFoundError(path)

        monkeypatch.setattr(cleanup.os, "listdir", boom)

        assert cleanup._scan_dir_jsonl(str(tmp_path), NOW) == (0, 0, NOW)


class TestWalAccumulation:
    def test_inside_the_interval_nothing_is_published(self, tmp_path):
        metrics = make_metrics()
        loader = make_loader(tmp_path, metrics=metrics, _last_wal_check_ts=NOW - 1.0)
        put(loader.wal_dir, "tick_1.jsonl", size=5)

        cleanup._check_wal_accumulation(loader)

        assert metrics.wal_directory_size_bytes.last is None
        assert loader._last_wal_check_ts == NOW - 1.0

    def test_missing_wal_directory_stamps_and_publishes_nothing(self, tmp_path):
        metrics = make_metrics()
        loader = make_loader(tmp_path, metrics=metrics)
        loader.wal_dir = str(tmp_path / "absent")

        cleanup._check_wal_accumulation(loader)

        assert loader._last_wal_check_ts == NOW
        assert metrics.wal_directory_size_bytes.last is None

    def test_each_tier_is_published_under_its_own_label(self, tmp_path):
        metrics = make_metrics()
        loader = make_loader(tmp_path, metrics=metrics)
        put(loader.wal_dir, "tick_1.jsonl", age_days=2, size=10)
        put(loader.wal_dir, "tick_2.jsonl", age_days=1, size=20)
        put(loader.archive_dir, "tick_0.jsonl", age_days=9, size=300)
        put(loader.dlq_dir, "dlq_1.jsonl", age_days=4, size=4000)

        cleanup._check_wal_accumulation(loader)

        assert metrics.wal_directory_bytes.values == {
            (("tier", "active"),): 30,
            (("tier", "archive"),): 300,
            (("tier", "dlq"),): 4000,
        }
        assert metrics.wal_file_count_tiered.values == {
            (("tier", "active"),): 2,
            (("tier", "archive"),): 1,
            (("tier", "dlq"),): 1,
        }

    def test_legacy_gauges_keep_following_the_active_tier(self, tmp_path):
        metrics = make_metrics()
        loader = make_loader(tmp_path, metrics=metrics)
        put(loader.wal_dir, "tick_1.jsonl", age_days=2, size=10)
        put(loader.archive_dir, "tick_0.jsonl", age_days=9, size=300)

        cleanup._check_wal_accumulation(loader)

        assert metrics.wal_directory_size_bytes.last == 10
        assert metrics.wal_file_count.last == 1
        assert metrics.wal_oldest_file_age_seconds.last == 2 * DAY
        assert metrics.wal_backlog_files.last == 1
        assert metrics.wal_replay_lag_seconds.last == 2 * DAY

    def test_an_empty_active_tier_reports_zero_age_and_zero_eta(self, tmp_path):
        metrics = make_metrics()
        loader = make_loader(tmp_path, metrics=metrics, _processed_files_total=5)

        cleanup._check_wal_accumulation(loader)

        assert metrics.wal_oldest_file_age_seconds.last == 0
        assert metrics.wal_replay_lag_seconds.last == 0
        assert metrics.wal_drain_eta_seconds.last == 0.0
        assert loader._eta_sample_last_processed == 5

    def test_eta_follows_the_drain_rate_since_the_previous_sample(self, tmp_path):
        metrics = make_metrics()
        loader = make_loader(
            tmp_path,
            metrics=metrics,
            _eta_sample_last_ts=NOW - 10.0,
            _eta_sample_last_processed=0,
            _processed_files_total=20,
        )
        for index in range(4):
            put(loader.wal_dir, f"tick_{index}.jsonl")

        cleanup._check_wal_accumulation(loader)

        assert metrics.wal_drain_eta_seconds.last == 2.0
        assert loader._eta_sample_last_ts == NOW
        assert loader._eta_sample_last_processed == 20

    def test_a_backlog_that_is_not_draining_reports_zero_eta(self, tmp_path):
        metrics = make_metrics()
        loader = make_loader(tmp_path, metrics=metrics, _processed_files_total=0)
        put(loader.wal_dir, "tick_1.jsonl")

        cleanup._check_wal_accumulation(loader)

        assert metrics.wal_backlog_files.last == 1
        assert metrics.wal_drain_eta_seconds.last == 0.0

    def test_without_a_metrics_registry_only_the_logs_remain(self, tmp_path):
        loader = make_loader(tmp_path, metrics=None)
        put(loader.wal_dir, "tick_1.jsonl", size=5)

        with capture_logs() as logs:
            cleanup._check_wal_accumulation(loader)

        assert logs == []
        assert loader._last_wal_check_ts == NOW

    def test_total_size_over_the_warning_threshold_warns_with_the_tier_split(self, tmp_path):
        loader = make_loader(tmp_path, _wal_size_warning_mb=1.0, _wal_size_critical_mb=50.0)
        put(loader.wal_dir, "tick_1.jsonl", size=MB // 2)
        put(loader.archive_dir, "tick_0.jsonl", size=MB)
        put(loader.dlq_dir, "dlq_1.jsonl", size=MB // 2)

        with capture_logs() as logs:
            cleanup._check_wal_accumulation(loader)

        warned = [entry for entry in logs if entry["event"] == "WAL directory large"]
        assert len(warned) == 1
        assert warned[0]["size_mb"] == 2.0
        assert warned[0]["file_count"] == 3
        assert (warned[0]["active_mb"], warned[0]["archive_mb"], warned[0]["dlq_mb"]) == (0.5, 1.0, 0.5)
        assert warned[0]["threshold_mb"] == 1.0
        assert [entry for entry in logs if entry["log_level"] == "critical"] == []

    def test_total_size_over_the_critical_threshold_is_logged_critical_only(self, tmp_path):
        loader = make_loader(tmp_path, _wal_size_warning_mb=0.5, _wal_size_critical_mb=1.0)
        put(loader.archive_dir, "tick_0.jsonl", size=2 * MB)

        with capture_logs() as logs:
            cleanup._check_wal_accumulation(loader)

        critical = [entry for entry in logs if entry["event"] == "WAL directory critically large"]
        assert len(critical) == 1
        assert critical[0]["log_level"] == "critical"
        assert critical[0]["threshold_mb"] == 1.0
        assert [entry for entry in logs if entry["event"] == "WAL directory large"] == []

    def test_size_below_both_thresholds_is_silent(self, tmp_path):
        loader = make_loader(tmp_path)
        put(loader.wal_dir, "tick_1.jsonl", size=10)

        with capture_logs() as logs:
            cleanup._check_wal_accumulation(loader)

        assert logs == []

    def test_a_failing_gauge_is_reported_not_raised(self, tmp_path):
        metrics = make_metrics()
        metrics.wal_directory_bytes = MagicMock()
        metrics.wal_directory_bytes.labels.side_effect = RuntimeError("registry torn down")
        loader = make_loader(tmp_path, metrics=metrics)

        with capture_logs() as logs:
            cleanup._check_wal_accumulation(loader)

        assert warnings_of(logs) == ["WAL accumulation check failed"]
        assert logs[0]["error"] == "registry torn down"


class TestLiveLoaderTieredAccumulation:
    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="WALLoaderService binds _loader_dlq.check_wal_accumulation; _loader_cleanup is imported by no src module",
    )
    def test_live_loader_publishes_the_archive_tier_gauges(self, tmp_path):
        wal_dir = tmp_path / "wal"
        archive_dir = wal_dir / "archive"
        archive_dir.mkdir(parents=True)
        (archive_dir / "tick_0.jsonl").write_bytes(b"x" * 300)
        loader = WALLoaderService(wal_dir=str(wal_dir), archive_dir=str(archive_dir))
        loader.metrics = MagicMock()

        loader._check_wal_accumulation()

        tiers = [call.kwargs.get("tier") for call in loader.metrics.wal_directory_bytes.labels.call_args_list]
        assert "archive" in tiers
