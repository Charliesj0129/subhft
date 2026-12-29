"""WAL writers: disk-pressure, orphan temp cleanup, callback faults and ordered retry on failed flushes."""

from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from hft_platform.recorder import wal as wal_module
from hft_platform.recorder.wal import WAL_RETAINED, WALBatchWriter, WALWriter

REAL_TIMER_LOOP = WALBatchWriter._flush_timer_loop


def patched_module(module: Any, **overrides: Any) -> SimpleNamespace:
    return SimpleNamespace(**{**vars(module), **overrides})


def os_with(**overrides: Any) -> SimpleNamespace:
    return patched_module(os, **overrides)


def refuse(*args: Any, **kwargs: Any) -> None:
    raise OSError("refused")


def broken_metrics() -> MagicMock:
    metrics = MagicMock()
    for name in (
        "wal_batch_flush_total",
        "wal_orphan_tmp_cleaned_total",
        "recorder_wal_skipped_rows_total",
    ):
        getattr(metrics, name).labels.side_effect = RuntimeError("metrics down")
    return metrics


def batch_writer(tmp_path, monkeypatch, **env: str) -> WALBatchWriter:
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    writer = WALBatchWriter(str(tmp_path))
    writer._metrics = None
    return writer


def run_one_tick(writer: WALBatchWriter, monkeypatch) -> None:
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) > 1:
            writer._timer_running = False

    monkeypatch.setattr(wal_module, "time", patched_module(time, sleep=sleep))
    writer._last_flush_ts = 0.0
    writer._timer_running = True
    REAL_TIMER_LOOP(writer)


def published_ids(tmp_path) -> list[int]:
    ids: list[int] = []
    for path in sorted(tmp_path.glob("batch_*.jsonl")):
        for line in path.read_text().splitlines():
            record = json.loads(line)
            if "id" in record:
                ids.append(record["id"])
    return ids


def warnings_and_errors(logs: list[dict]) -> list[str]:
    return [e["event"] for e in logs if e["log_level"] in ("warning", "error", "critical")]


class TestWalWriter:
    def test_a_retained_marker_is_falsy_so_callers_treat_it_as_not_durable(self):
        assert bool(WAL_RETAINED) is False

    def test_a_pending_directory_sync_that_fails_is_reported_as_still_owed(self, tmp_path, monkeypatch):
        writer = WALWriter(str(tmp_path))
        writer._pending_dir_fsync = True
        monkeypatch.setattr(writer, "_maybe_fsync_dir", refuse)

        with capture_logs() as logs:
            assert writer.sync_pending_directory() is False

        assert warnings_and_errors(logs) == ["wal_directory_sync_failed"]
        assert writer._pending_dir_fsync is True

    def test_a_disk_full_skip_is_counted_and_refused_without_a_metrics_registry(self, tmp_path):
        writer = WALWriter(str(tmp_path))
        writer._metrics = None

        with capture_logs() as logs:
            assert writer._handle_disk_pressure_skip("orders", 3, writer="wal") is False

        assert writer._disk_full_count == 3
        assert warnings_and_errors(logs) == ["WAL write skipped - disk full circuit breaker active"]

    def test_a_disk_that_stays_full_reports_the_breaker_only_once(self, tmp_path, monkeypatch):
        writer = WALWriter(str(tmp_path))
        writer._metrics = None
        writer._disk_check_interval_s = 0.0
        low = SimpleNamespace(f_bavail=1, f_frsize=1024)
        monkeypatch.setattr(wal_module, "os", os_with(statvfs=lambda path: low))

        with capture_logs() as logs:
            assert writer._check_disk_space() is False
            assert writer._check_disk_space() is False

        assert [e["log_level"] for e in logs] == ["critical"]

    @pytest.mark.parametrize("metrics_mode", ["absent", "raises"])
    def test_a_failed_publish_removes_its_temp_file_whatever_the_metrics_state(
        self, tmp_path, monkeypatch, metrics_mode
    ):
        writer = WALWriter(str(tmp_path))
        writer._metrics = None if metrics_mode == "absent" else broken_metrics()
        monkeypatch.setattr(wal_module, "os", os_with(link=refuse))

        with pytest.raises(OSError, match="refused"):
            writer._write_sync_atomic(str(tmp_path / "orders_1_1.jsonl"), [{"id": 1}])

        assert os.listdir(tmp_path) == []

    def test_a_temp_file_that_cannot_be_removed_is_reported_and_the_write_error_still_surfaces(
        self, tmp_path, monkeypatch
    ):
        writer = WALWriter(str(tmp_path))
        writer._metrics = None
        monkeypatch.setattr(wal_module, "os", os_with(link=refuse, unlink=refuse))

        with capture_logs() as logs, pytest.raises(OSError, match="refused"):
            writer._write_sync_atomic(str(tmp_path / "orders_1_1.jsonl"), [{"id": 1}])

        assert warnings_and_errors(logs) == ["wal_orphan_tmp_unlink_failed"]
        assert [f for f in os.listdir(tmp_path) if f.endswith(".tmp")] != []


class TestBatchWriterAdmission:
    def test_a_disk_full_skip_without_metrics_still_refuses_the_rows(self, tmp_path, monkeypatch):
        writer = batch_writer(tmp_path, monkeypatch)

        assert writer._handle_disk_pressure_skip("orders", 4) is False
        assert writer._disk_full_count == 4

    @pytest.mark.asyncio
    @pytest.mark.parametrize("metrics_mode", ["absent", "raises"])
    async def test_rows_refused_after_a_write_failure_are_reported_even_when_metrics_fail(
        self, tmp_path, monkeypatch, metrics_mode
    ):
        writer = batch_writer(tmp_path, monkeypatch)
        writer._metrics = None if metrics_mode == "absent" else broken_metrics()
        writer._write_failing = True
        writer._failure_max_rows = 1
        await writer.add("orders", [{"id": 1}])

        with capture_logs() as logs:
            assert await writer.add("orders", [{"id": 2}, {"id": 3}]) is False

        assert warnings_and_errors(logs) == ["WAL batch buffer full; refusing rows"]
        assert writer._buffer == {"orders": [{"id": 1}]}


class TestAsyncFlush:
    @pytest.mark.asyncio
    async def test_a_failing_success_listener_does_not_fail_a_durable_flush(self, tmp_path, monkeypatch):
        writer = batch_writer(tmp_path, monkeypatch)
        writer._timer_success_callback = refuse
        await writer.add("orders", [{"id": 1}])

        with capture_logs() as logs:
            assert await writer.flush() is True

        assert "WAL flush success notification failed" in warnings_and_errors(logs)
        assert published_ids(tmp_path) == [1]

    @pytest.mark.asyncio
    async def test_rows_that_arrive_during_a_failed_columnar_write_are_retried_after_it(self, tmp_path, monkeypatch):
        writer = batch_writer(tmp_path, monkeypatch)
        real_write = writer._write_batch_sync
        await writer.add_columnar("orders", ["id"], [[1]], 1)

        def fail_after_newer_rows(data: dict, approx_bytes: int, columnar: dict | None = None) -> None:
            writer._buffer.setdefault("orders", []).append({"id": 2})
            writer._buffer_rows += 1
            raise OSError("disk failure")

        monkeypatch.setattr(writer, "_write_batch_sync", fail_after_newer_rows)
        assert await writer.flush() is False
        assert writer._buffer == {}
        assert [count for _, _, count in writer._columnar_buffer["orders"]] == [1, 1]

        monkeypatch.setattr(writer, "_write_batch_sync", real_write)
        assert await writer.flush() is True

        assert published_ids(tmp_path) == [1, 2]

    @pytest.mark.asyncio
    async def test_a_failed_publish_removes_its_temp_file_whatever_the_metrics_state(self, tmp_path, monkeypatch):
        writer = batch_writer(tmp_path, monkeypatch)
        writer._metrics = broken_metrics()
        monkeypatch.setattr(wal_module, "os", os_with(link=refuse))

        with pytest.raises(OSError, match="refused"):
            writer._write_batch_sync({"orders": [{"id": 1}]}, 0, None)

        assert os.listdir(tmp_path) == []

    @pytest.mark.asyncio
    async def test_a_batch_temp_file_that_cannot_be_removed_is_reported(self, tmp_path, monkeypatch):
        writer = batch_writer(tmp_path, monkeypatch)
        monkeypatch.setattr(wal_module, "os", os_with(link=refuse, unlink=refuse))

        with capture_logs() as logs, pytest.raises(OSError, match="refused"):
            writer._write_batch_sync({"orders": [{"id": 1}]}, 0, None)

        assert warnings_and_errors(logs) == ["wal_orphan_tmp_unlink_failed"]

    @pytest.mark.asyncio
    async def test_a_second_table_that_would_overflow_the_file_starts_a_new_one(self, tmp_path, monkeypatch):
        writer = batch_writer(tmp_path, monkeypatch)
        writer._file_max_bytes = 330

        writer._write_batch_sync({"orders": [{"id": 1}], "fills": [{"id": 2}]}, 0, None)

        files = sorted(tmp_path.glob("batch_*.jsonl"))
        tables = [
            [json.loads(line)["__wal_table__"] for line in path.read_text().splitlines() if "__wal_table__" in line]
            for path in files
        ]
        assert sorted(tables) == [["fills"], ["orders"]]


class TestTimerLoop:
    @pytest.mark.asyncio
    async def test_a_successful_tick_flushes_even_without_a_metrics_registry(self, tmp_path, monkeypatch):
        writer = batch_writer(tmp_path, monkeypatch)
        await writer.add("orders", [{"id": 1}])

        run_one_tick(writer, monkeypatch)

        assert published_ids(tmp_path) == [1]
        assert writer._flush_in_progress is False

    @pytest.mark.asyncio
    async def test_a_successful_tick_survives_failing_metrics_and_a_failing_success_listener(
        self, tmp_path, monkeypatch
    ):
        writer = batch_writer(tmp_path, monkeypatch)
        writer._metrics = broken_metrics()
        writer._timer_success_callback = refuse
        await writer.add("orders", [{"id": 1}])

        with capture_logs() as logs:
            run_one_tick(writer, monkeypatch)

        assert "WAL timer success notification failed" in warnings_and_errors(logs)
        assert published_ids(tmp_path) == [1]
        assert writer._flush_in_progress is False

    @pytest.mark.asyncio
    async def test_a_tick_that_finishes_after_another_failure_keeps_the_writer_in_failure_mode(
        self, tmp_path, monkeypatch
    ):
        writer = batch_writer(tmp_path, monkeypatch)
        real_write = writer._write_batch_sync
        await writer.add("orders", [{"id": 1}])
        writer._write_failing = True
        writer._admission_stopped = True

        def write_while_another_flush_fails(data: dict, approx_bytes: int, columnar: dict | None = None) -> None:
            writer._failure_generation += 1
            real_write(data, approx_bytes, columnar)

        monkeypatch.setattr(writer, "_write_batch_sync", write_while_another_flush_fails)

        run_one_tick(writer, monkeypatch)

        assert published_ids(tmp_path) == [1]
        assert writer._write_failing is True
        assert writer._admission_stopped is True

    @pytest.mark.asyncio
    async def test_a_failed_tick_retains_the_rows_and_survives_failing_listeners_and_metrics(
        self, tmp_path, monkeypatch
    ):
        writer = batch_writer(tmp_path, monkeypatch)
        writer._metrics = broken_metrics()
        writer._timer_failure_callback = refuse
        monkeypatch.setattr(writer, "_write_batch_sync", refuse)
        await writer.add("orders", [{"id": 1}])

        with capture_logs() as logs:
            run_one_tick(writer, monkeypatch)

        assert "WAL timer failure notification failed" in warnings_and_errors(logs)
        assert "WAL batch timer flush failed; retaining data" in warnings_and_errors(logs)
        assert writer._buffer == {"orders": [{"id": 1}]}
        assert writer._admission_stopped is True


class TestStop:
    @pytest.mark.asyncio
    async def test_a_failed_final_flush_returns_columnar_rows_to_the_buffer(self, tmp_path, monkeypatch):
        writer = batch_writer(tmp_path, monkeypatch)
        await writer.add_columnar("orders", ["id"], [[1, 2]], 2)
        monkeypatch.setattr(writer, "_write_batch_sync", refuse)

        with capture_logs() as logs:
            writer.stop()

        assert warnings_and_errors(logs) == ["WAL batch final flush failed — merging data back"]
        assert writer._buffer_rows == 2
        assert [(names, count) for names, _, count in writer._columnar_buffer["orders"]] == [(["id"], 2)]
