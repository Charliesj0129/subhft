"""RecorderService failure paths: bad rows, metrics outages, WAL recovery and shutdown flushing."""

from __future__ import annotations

import asyncio
import os
import warnings
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.recorder import worker as worker_mod
from hft_platform.recorder.wal import WAL_RETAINED
from hft_platform.recorder.worker import (
    RecorderService,
    _enum_name,
    _extract_explanation_values,
    _extract_intent_values,
    _extract_pnl_snapshot_values,
    _extract_typed_intent_values,
    _sweep_wal_orphan_tmpfiles,
)


@pytest.fixture(autouse=True)
def clean_recorder_env(monkeypatch):
    for name in (
        "HFT_RECORDER_MODE",
        "HFT_CLICKHOUSE_ENABLED",
        "HFT_DISABLE_CLICKHOUSE",
        "HFT_EXPLANATION_RECORDER_ENABLED",
        "HFT_LOOP_ID",
        "HFT_RECORDER_BATCHER_FLUSH_TIMEOUT_S",
        "HFT_RECORDER_SHUTDOWN_TIMEOUT_S",
    ):
        monkeypatch.delenv(name, raising=False)


def make_service() -> RecorderService:
    with patch("hft_platform.recorder.worker.DataWriter") as writer_cls:
        writer = writer_cls.return_value
        writer.connect_async = AsyncMock()
        writer.write = AsyncMock()
        writer.write_columnar = AsyncMock()
        writer.shutdown = AsyncMock()
        writer.set_health_tracker = MagicMock()
        return RecorderService(asyncio.Queue())


async def run_until_idle(service: RecorderService) -> None:
    task = asyncio.create_task(service.run())
    await asyncio.wait_for(service.queue.join(), timeout=5)
    task.cancel()
    await asyncio.wait_for(task, timeout=5)


class FailingDict(dict):
    def get(self, key: str, default: Any = None) -> Any:
        raise RuntimeError("row is unreadable")


class TestRowExtractors:
    def test_an_unreadable_pnl_snapshot_row_is_dropped(self):
        assert _extract_pnl_snapshot_values(FailingDict(snapshot_ts=1)) is None

    @pytest.mark.parametrize(("value", "expected"), [(0, "BUY"), (1, "SELL"), (99, "99"), ("x", "x"), (None, "None")])
    def test_an_enum_column_falls_back_to_the_raw_value_when_it_is_not_a_member(self, value, expected):
        from hft_platform.contracts.strategy import Side

        assert _enum_name(Side, value) == expected

    def test_a_typed_intent_frame_with_a_non_numeric_field_is_dropped_with_a_trail(self):
        frame = ("typed_intent_v1", "not-a-number") + (0,) * 15

        with capture_logs() as logs:
            assert _extract_typed_intent_values(frame, 5) is None

        assert [e["event"] for e in logs] == ["typed_intent_extract_failed"]

    def test_an_intent_object_with_an_unparseable_field_is_dropped(self):
        intent = SimpleNamespace(intent_id="not-a-number")

        with capture_logs() as logs:
            assert _extract_intent_values({"intent": intent, "ingest_ts": 1}) is None

        assert [e["event"] for e in logs] == ["operation_fallback"]

    def test_explanation_payloads_are_decoded_serialised_or_stringified(self):
        class Unserialisable:
            def __repr__(self) -> str:
                return "<odd>"

        row = {
            "trace_id": "t-1",
            "feature_snapshot": b"raw-bytes",
            "strategy_decision": {"signal": 1},
            "risk_decision": Unserialisable(),
            "order": "plain-text",
            "ts_emit": 7,
        }

        values = _extract_explanation_values(row)

        assert values[0] == "t-1"
        assert values[9] == "raw-bytes"
        assert values[10] == '{"signal":1}'
        assert values[11] == "<odd>"
        assert values[12] == "plain-text"
        assert values[17] == 7

    def test_an_explanation_object_with_a_bad_timestamp_is_dropped(self):
        row = SimpleNamespace(trace_id="t-1", ts_emit="not-a-number")

        with capture_logs() as logs:
            assert _extract_explanation_values(row) is None

        assert [e["event"] for e in logs] == ["operation_fallback"]


class TestOrphanTmpSweep:
    def make_tmp(self, directory, name: str, age_s: float) -> str:
        path = os.path.join(directory, name)
        with open(path, "w") as handle:
            handle.write("partial")
        stamp = os.path.getmtime(path) - age_s
        os.utime(path, (stamp, stamp))
        return path

    def test_a_missing_directory_sweeps_nothing(self, tmp_path):
        assert _sweep_wal_orphan_tmpfiles(str(tmp_path / "absent")) == 0

    def test_only_tmp_files_older_than_the_limit_are_removed_and_counted(self, tmp_path):
        old = self.make_tmp(tmp_path, "tmp_old.tmp", 3600)
        fresh = self.make_tmp(tmp_path, "tmp_fresh.tmp", 1)

        with capture_logs() as logs:
            assert _sweep_wal_orphan_tmpfiles(str(tmp_path)) == 1

        assert not os.path.exists(old)
        assert os.path.exists(fresh)
        assert [e["event"] for e in logs] == ["wal_orphan_tmp_cleaned", "wal_orphan_tmp_sweep_complete"]

    def test_a_file_that_vanishes_before_stat_is_skipped(self, tmp_path):
        ghost = str(tmp_path / "tmp_ghost.tmp")

        with patch("glob.glob", return_value=[ghost]):
            assert _sweep_wal_orphan_tmpfiles(str(tmp_path)) == 0

    def test_a_file_that_cannot_be_unlinked_is_reported_and_kept(self, tmp_path):
        old = self.make_tmp(tmp_path, "tmp_old.tmp", 3600)

        with patch.object(worker_mod.os, "unlink", side_effect=PermissionError("locked")):
            with capture_logs() as logs:
                assert _sweep_wal_orphan_tmpfiles(str(tmp_path)) == 0

        assert os.path.exists(old)
        assert [(e["event"], e["error"]) for e in logs] == [("wal_orphan_tmp_unlink_failed", "locked")]

    @pytest.mark.parametrize("registry", [None, "raises"])
    def test_an_unusable_metrics_registry_does_not_stop_the_sweep(self, tmp_path, monkeypatch, registry):
        old = self.make_tmp(tmp_path, "tmp_old.tmp", 3600)

        def get() -> Any:
            if registry == "raises":
                raise RuntimeError("registry down")
            return None

        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(get))

        assert _sweep_wal_orphan_tmpfiles(str(tmp_path)) == 1
        assert not os.path.exists(old)


class TestConstruction:
    @pytest.mark.parametrize(
        ("name", "value"),
        [("HFT_EXPLANATION_RECORDER_ENABLED", "1"), ("HFT_LOOP_ID", "loop-7")],
    )
    def test_the_explanation_batcher_is_added_when_opted_in_or_in_a_loop_run(self, monkeypatch, name, value):
        monkeypatch.setenv(name, value)

        service = make_service()

        assert "explanations" in service.batchers

    def test_the_explanation_batcher_is_absent_by_default(self):
        assert "explanations" not in make_service().batchers


class TestRecoverWal:
    @pytest.mark.asyncio
    async def test_the_deprecated_disable_flag_warns_and_skips_recovery(self, monkeypatch):
        monkeypatch.setenv("HFT_CLICKHOUSE_ENABLED", "1")
        monkeypatch.setenv("HFT_DISABLE_CLICKHOUSE", "1")
        service = make_service()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with capture_logs() as logs:
                await service.recover_wal()

        assert [w.category for w in caught] == [DeprecationWarning]
        assert [e["event"] for e in logs] == [
            "Deprecated env var HFT_DISABLE_CLICKHOUSE used; migrate to HFT_CLICKHOUSE_ENABLED=0",
            "Skipping WAL Recovery (ClickHouse disabled or wal_first mode)",
        ]

    @pytest.mark.asyncio
    async def test_a_loader_that_cannot_be_built_is_logged_not_raised(self, monkeypatch):
        monkeypatch.setenv("HFT_CLICKHOUSE_ENABLED", "1")
        service = make_service()

        with patch("hft_platform.recorder.loader.WALLoaderService", side_effect=OSError("wal dir missing")):
            with capture_logs() as logs:
                await service.recover_wal()

        assert [(e["event"], e["error"]) for e in logs] == [("WAL Recovery Failed", "wal dir missing")]


class TestRunLoopFaults:
    @pytest.mark.asyncio
    async def test_a_failing_orphan_sweep_does_not_stop_the_recorder(self, monkeypatch):
        service = make_service()
        monkeypatch.setattr(worker_mod, "_sweep_wal_orphan_tmpfiles", MagicMock(side_effect=OSError("scan failed")))
        await service.queue.put({"topic": "unknown_topic", "data": {}})

        with capture_logs() as logs:
            await run_until_idle(service)

        assert [e["error"] for e in logs if e["event"] == "wal_orphan_tmp_sweep_failed"] == ["scan failed"]
        assert service._unknown_topic_drops == 1

    @pytest.mark.asyncio
    async def test_a_metrics_outage_never_stops_unknown_topic_accounting(self, monkeypatch):
        service = make_service()

        def broken() -> None:
            raise RuntimeError("registry down")

        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(broken))
        await service.queue.put({"topic": "unknown_topic", "data": {}})

        with capture_logs() as logs:
            await run_until_idle(service)

        assert service._unknown_topic_drops == 1
        assert [e["event"] for e in logs if e["log_level"] == "warning"] == ["recorder_unknown_topic_dropped"]

    @pytest.mark.asyncio
    async def test_a_batcher_failure_marks_the_recorder_unhealthy_even_without_a_process_error_metric(
        self, monkeypatch
    ):
        service = make_service()
        service.batchers["market_data"].add = AsyncMock(side_effect=RuntimeError("batch boom"))
        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(lambda: SimpleNamespace()))
        await service.queue.put({"topic": "market_data", "data": {"symbol": "TXFA6"}})

        with capture_logs() as logs:
            await run_until_idle(service)

        assert service.healthy is False
        assert service._process_errors == 1
        assert [e["error"] for e in logs if e["event"] == "recorder_process_error"] == ["batch boom"]

    @pytest.mark.asyncio
    async def test_a_batcher_failure_survives_a_metrics_registry_that_raises(self, monkeypatch):
        service = make_service()
        service.batchers["market_data"].add = AsyncMock(side_effect=RuntimeError("batch boom"))

        def broken() -> None:
            raise RuntimeError("registry down")

        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(broken))
        await service.queue.put({"topic": "market_data", "data": {}})

        await run_until_idle(service)

        assert service.healthy is False
        assert service._process_errors == 1

    @pytest.mark.asyncio
    async def test_a_cancel_arriving_mid_item_unwinds_to_a_clean_shutdown(self):
        service = make_service()
        entered = asyncio.Event()

        async def stuck(data: Any) -> None:
            entered.set()
            await asyncio.Event().wait()

        service.batchers["market_data"].add = stuck
        await service.queue.put({"topic": "market_data", "data": {}})
        task = asyncio.create_task(service.run())
        await asyncio.wait_for(entered.wait(), timeout=5)

        task.cancel()
        await asyncio.wait_for(task, timeout=5)

        assert service.running is False
        assert service._shutdown_drained is True

    @pytest.mark.asyncio
    async def test_a_second_cancel_during_the_shutdown_flush_is_logged_and_shutdown_still_completes(self):
        service = make_service()
        entered = asyncio.Event()

        async def stuck_flush() -> None:
            entered.set()
            await asyncio.Event().wait()

        service._shutdown_flush = stuck_flush
        task = asyncio.create_task(service.run())
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.wait_for(entered.wait(), timeout=5)

        with capture_logs() as logs:
            task.cancel()
            await asyncio.wait_for(task, timeout=5)

        assert [e["event"] for e in logs if e["event"] == "recorder_shutdown_flush_cancelled"] == [
            "recorder_shutdown_flush_cancelled"
        ]
        assert service._shutdown_drained is True

    @pytest.mark.asyncio
    async def test_a_wal_first_write_failure_survives_a_metrics_registry_that_raises(self, monkeypatch):
        monkeypatch.setenv("HFT_RECORDER_MODE", "wal_first")
        wal_writer = MagicMock()
        wal_writer.write = AsyncMock(return_value=False)
        wal_writer.flush = AsyncMock(return_value=True)
        with (
            patch("hft_platform.recorder.disk_monitor.DiskPressureMonitor", return_value=MagicMock()),
            patch("hft_platform.recorder.wal.WALBatchWriter", return_value=MagicMock()),
            patch("hft_platform.recorder.wal_first.WALFirstWriter", return_value=wal_writer),
        ):
            service = make_service()

            def broken() -> None:
                raise RuntimeError("registry down")

            monkeypatch.setattr(MetricsRegistry, "get", staticmethod(broken))
            await service.queue.put({"topic": "market_data", "data": {"symbol": "TXFA6"}})

            await run_until_idle(service)

        assert service.healthy is False
        assert service.health_tracker.get_health()["event_counts"] == {"data_loss": 1}


class TestRunLoopExit:
    @pytest.mark.asyncio
    async def test_clearing_the_running_flag_ends_the_loop_after_the_current_item(self):
        service = make_service()
        seen: list[Any] = []

        async def add(data: Any) -> None:
            seen.append(data)
            service.running = False

        service.batchers["market_data"].add = add
        await service.queue.put({"topic": "market_data", "data": {"symbol": "TXFA6"}})
        await service.queue.put({"topic": "market_data", "data": {"symbol": "MXFA6"}})

        await asyncio.wait_for(service.run(), timeout=5)

        assert seen[0] == {"symbol": "TXFA6"}
        assert service._shutdown_drained is True


class TestDrainOnShutdown:
    @pytest.mark.asyncio
    async def test_an_item_for_an_unknown_topic_is_discarded_by_the_drain(self):
        service = make_service()
        await service.queue.put({"topic": "no_such_topic", "data": {}})

        assert await service._drain_queue_into_batchers() == 0
        assert service.queue.empty()

    @pytest.mark.asyncio
    async def test_a_retained_wal_write_is_counted_as_drained_and_marks_the_wal_unhealthy(self, monkeypatch):
        monkeypatch.setenv("HFT_RECORDER_MODE", "wal_first")
        service = make_service()
        service._wal_first_writer = SimpleNamespace(write=AsyncMock(return_value=WAL_RETAINED))
        await service.queue.put({"topic": "market_data", "data": {"symbol": "TXFA6"}})

        drained = await service._drain_queue_into_batchers()

        assert drained == 1
        assert service.healthy is False
        assert service._wal_retry_unhealthy is True

    @pytest.mark.asyncio
    async def test_a_queue_that_empties_under_the_drain_stops_it_quietly(self):
        service = make_service()

        class RacyQueue:
            def __init__(self) -> None:
                self.checks = 0

            def empty(self) -> bool:
                self.checks += 1
                return self.checks > 1

            def get_nowait(self) -> Any:
                raise asyncio.QueueEmpty

        service.queue = RacyQueue()

        assert await service._drain_queue_into_batchers() == 0

    def test_a_metrics_outage_does_not_hide_a_shutdown_wal_failure(self, monkeypatch):
        service = make_service()

        def broken() -> None:
            raise RuntimeError("registry down")

        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(broken))

        with capture_logs() as logs:
            service._record_shutdown_wal_failure()

        assert service.healthy is False
        assert [e["event"] for e in logs if e["event"] == "operation_failed"] == ["operation_failed"]

    def test_a_direct_wal_success_is_ignored_while_the_batch_writer_refuses_admission(self):
        service = make_service()
        service.writer._wal_batch_writer = SimpleNamespace(_admission_stopped=True)
        service._direct_wal_failure = True
        before = service.last_write_ok

        service._record_direct_wal_success(before + 1_000)

        assert service._direct_wal_failure is True
        assert service.last_write_ok == before

    def test_a_direct_wal_success_without_a_batch_writer_changes_nothing(self):
        service = make_service()
        service.writer._wal_batch_writer = None
        service._direct_wal_failure = True

        service._record_direct_wal_success(10)

        assert service._direct_wal_failure is True


class TestShutdownFlushTimeouts:
    @pytest.mark.asyncio
    async def test_a_hung_batcher_is_timed_out_while_the_others_still_flush_and_the_writer_closes(self, monkeypatch):
        monkeypatch.setenv("HFT_RECORDER_BATCHER_FLUSH_TIMEOUT_S", "0.01")
        service = make_service()
        flushed: list[str] = []

        class Hung:
            async def force_flush(self) -> None:
                await asyncio.Event().wait()

        class Healthy:
            async def force_flush(self) -> None:
                flushed.append("fills")

        service.batchers = {"orders": Hung(), "fills": Healthy()}

        with capture_logs() as logs:
            await service._shutdown_flush()

        assert flushed == ["fills"]
        timeout_logs = [e for e in logs if e["event"] == "recorder_shutdown_batchers_timed_out"]
        assert [(e["flushed"], e["timed_out"]) for e in timeout_logs] == [(["fills"], ["orders"])]
        assert [e["topic"] for e in logs if e["event"] == "recorder_batcher_flush_timeout"] == ["orders"]
        service.writer.shutdown.assert_awaited_once()
