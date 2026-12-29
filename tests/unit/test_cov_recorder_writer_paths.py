"""DataWriter failure paths: ClickHouse faults fall back to the WAL, and telemetry faults never stop a write."""

from __future__ import annotations

import asyncio
import importlib.util
import socket
import sys
import threading
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.recorder import wal as wal_mod
from hft_platform.recorder import writer as writer_mod
from hft_platform.recorder.writer import DataWriter, WriterDoubleFaultError
from tests.unit.time_stub import sleepless_time
from tests.unit.wal_timer_guard import guard_wal_timer_threads

COLUMNS = ["symbol", "price"]
COLUMN_DATA = [["TXFA6", "TXFA6"], [100, 101]]
ROWS = [{"symbol": "TXFA6", "price": 100}, {"symbol": "TXFA6", "price": 101}]


@pytest.fixture(autouse=True)
def wal_timer_threads_end_with_the_test(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    yield from guard_wal_timer_threads(monkeypatch)


@pytest.fixture
def env(monkeypatch):
    for name, value in {
        "HFT_CLICKHOUSE_ENABLED": "1",
        "HFT_CH_MAX_RETRIES": "2",
        "HFT_CH_BASE_DELAY_S": "0.01",
        "HFT_CH_MAX_BACKOFF_S": "0.1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("HFT_CLICKHOUSE_PORT", raising=False)
    monkeypatch.delenv("HFT_CH_INSERT_LOG_SUCCESS", raising=False)
    monkeypatch.delenv("HFT_DISABLE_CLICKHOUSE", raising=False)
    return monkeypatch


@pytest.fixture
def writer(tmp_path, env) -> DataWriter:
    w = DataWriter(wal_dir=str(tmp_path))
    w._wal_batch_enabled = False
    w.wal.write = AsyncMock(return_value=True)
    w.connected = True
    w.ch_client = MagicMock()
    w.reconnects = []
    w._schedule_reconnect = w.reconnects.append
    return w


def patched_module(module: Any, **overrides: Any) -> SimpleNamespace:
    return SimpleNamespace(**{**vars(module), **overrides})


class Tracker:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def record_event(self, name: str, **fields: Any) -> None:
        self.events.append((name, fields))


class ImmediateThread:
    """A Thread stand-in that runs its target synchronously when started."""

    def __init__(self, target: Any = None, name: str = "", daemon: bool = False) -> None:
        self.target = target

    def start(self) -> None:
        self.target()

    def is_alive(self) -> bool:
        return False


class TestConstruction:
    def test_a_pool_larger_than_the_insert_semaphore_is_cut_back_to_it(self, tmp_path, env):
        env.setenv("HFT_CH_INSERT_POOL_SIZE", "9")
        env.setenv("HFT_CH_MAX_CONCURRENT_INSERTS", "3")

        with capture_logs() as logs:
            w = DataWriter(wal_dir=str(tmp_path))

        assert w._pool_size == 3
        assert [e["event"] for e in logs if e["log_level"] == "debug"] == [
            "ch_pool_size_exceeds_semaphore_ceiling_reducing"
        ]

    def test_an_http_port_override_on_a_http_default_leaves_no_interface_key(self, tmp_path, env):
        env.setenv("HFT_CLICKHOUSE_PORT", "8123")

        w = DataWriter(ch_port=8123, wal_dir=str(tmp_path))

        assert w.ch_params["port"] == 8123
        assert "interface" not in w.ch_params

    def test_an_unavailable_metrics_registry_leaves_the_writer_without_metrics(self, tmp_path, env):
        def broken() -> None:
            raise RuntimeError("registry down")

        env.setattr(MetricsRegistry, "get", staticmethod(broken))

        w = DataWriter(wal_dir=str(tmp_path))

        assert w.metrics is None

    def test_the_module_loads_without_the_clickhouse_driver(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "clickhouse_connect", None)
        spec = importlib.util.spec_from_file_location("writer_without_driver", writer_mod.__file__)
        module = importlib.util.module_from_spec(spec)

        spec.loader.exec_module(module)

        assert module.clickhouse_connect is None


class TestWalFailureReporting:
    def test_a_failing_failure_callback_is_logged_not_raised(self, writer):
        def boom() -> None:
            raise RuntimeError("pager down")

        writer._wal_failure_callback = boom

        with capture_logs() as logs:
            writer._report_retained_wal_failure("ticks", 4)

        assert [(e["event"], e["error_type"]) for e in logs] == [
            ("wal_retained_failure_notification_failed", "RuntimeError")
        ]

    def test_a_failing_health_tracker_does_not_block_the_failure_callback(self, writer):
        called: list[int] = []

        class BrokenTracker:
            def record_event(self, name: str, **fields: Any) -> None:
                raise ValueError("tracker closed")

        writer._health_tracker = BrokenTracker()
        writer._wal_failure_callback = lambda: called.append(1)

        with capture_logs() as logs:
            writer._report_retained_wal_failure("ticks", 4)

        assert called == [1]
        assert [(e["event"], e["error_type"]) for e in logs] == [("wal_retained_health_event_failed", "ValueError")]

    def test_a_batch_writer_that_cannot_start_is_retried_on_the_next_call(self, writer, monkeypatch):
        writer._wal_batch_enabled = True
        attempts: list[str] = []

        class Flaky:
            def __init__(self, wal_dir: str) -> None:
                attempts.append(wal_dir)
                if len(attempts) == 1:
                    raise OSError("wal dir read-only")

        monkeypatch.setattr(wal_mod, "WALBatchWriter", Flaky)

        assert writer._get_wal_batch_writer() is None
        second = writer._get_wal_batch_writer()

        assert isinstance(second, Flaky)
        assert len(attempts) == 2
        assert writer._wal_batch_writer is second

    def test_a_table_lock_created_by_a_racing_thread_is_reused(self, writer):
        existing = threading.Lock()

        class Racy(dict):
            def get(self, key: str, default: Any = None) -> Any:
                return default

        writer._ch_locks = Racy({"ticks": existing})

        assert writer._get_table_lock("ticks") is existing


class TestConnect:
    def prepare(self, writer: DataWriter, failures: int) -> list[str]:
        calls: list[str] = []
        attempts: list[int] = []

        def create() -> Any:
            attempts.append(1)
            if len(attempts) <= failures:
                raise ConnectionError("ch refused")
            return MagicMock()

        writer._create_clickhouse_client = create
        writer._init_schema = lambda: calls.append("schema")
        writer._start_heartbeat_thread = lambda: calls.append("heartbeat")
        writer.metrics = MagicMock()
        writer.connected = False
        writer._max_retries = 2
        return calls

    def test_a_successful_connect_publishes_health_one_and_starts_the_heartbeat(self, writer, monkeypatch):
        calls = self.prepare(writer, failures=0)

        writer.connect()

        assert writer.connected is True
        assert calls == ["schema", "heartbeat"]
        writer.metrics.clickhouse_connection_health.set.assert_called_once_with(1)

    def test_a_connect_that_fails_every_attempt_publishes_health_zero_and_stays_wal_only(self, writer, monkeypatch):
        self.prepare(writer, failures=5)
        monkeypatch.setattr(writer_mod, "time", sleepless_time())

        with capture_logs() as logs:
            writer.connect()

        assert writer.connected is False
        writer.metrics.clickhouse_connection_health.set.assert_called_once_with(0)
        assert [e["event"] for e in logs if e["log_level"] == "warning"] == [
            "ClickHouse connection failed, retrying with backoff...",
            "ClickHouse connection failed after max retries, falling back to WAL",
        ]

    @pytest.mark.asyncio
    async def test_async_connect_publishes_health_one_once_connected(self, writer):
        calls = self.prepare(writer, failures=0)

        await writer.connect_async()

        assert writer.connected is True
        assert calls == ["schema", "heartbeat"]
        writer.metrics.clickhouse_connection_health.set.assert_called_once_with(1)

    @pytest.mark.asyncio
    async def test_async_connect_backs_off_between_attempts_then_connects(self, writer, monkeypatch):
        calls = self.prepare(writer, failures=1)
        slept: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            slept.append(seconds)

        monkeypatch.setattr(writer_mod, "asyncio", patched_module(asyncio, sleep=fake_sleep))

        await writer.connect_async()

        assert len(slept) == 1
        assert slept[0] >= 0.1
        assert writer.connected is True
        assert calls == ["schema", "heartbeat"]

    @pytest.mark.asyncio
    async def test_async_connect_that_fails_every_attempt_publishes_health_zero(self, writer, monkeypatch):
        self.prepare(writer, failures=5)

        async def fake_sleep(seconds: float) -> None:
            return None

        monkeypatch.setattr(writer_mod, "asyncio", patched_module(asyncio, sleep=fake_sleep))

        await writer.connect_async()

        assert writer.connected is False
        writer.metrics.clickhouse_connection_health.set.assert_called_once_with(0)


class TestSchemaAndHeartbeat:
    def test_a_schema_metric_that_cannot_be_set_does_not_fail_schema_init(self, writer, monkeypatch):
        monkeypatch.setattr(writer_mod, "apply_schema", lambda client: None)
        writer.metrics = MagicMock()
        writer.metrics.recorder_schema_init_failed.set.side_effect = RuntimeError("gauge gone")

        writer._init_schema()

        assert writer._schema_initialized is True

    def test_a_failed_heartbeat_marks_the_connection_stale_and_schedules_a_reconnect(self, writer, monkeypatch):
        writer.metrics = MagicMock()
        writer.ch_enabled = True
        writer.ch_client.command.side_effect = ConnectionError("gone")
        monkeypatch.setattr(writer_mod, "time", sleepless_time())
        monkeypatch.setattr(writer_mod, "threading", patched_module(threading, Thread=ImmediateThread))
        writer._heartbeat_running = False

        writer._start_heartbeat_thread()

        assert writer.connected is False
        assert writer.ch_client is None
        writer.metrics.clickhouse_connection_health.set.assert_called_once_with(0)
        assert writer.reconnects == ["heartbeat_failed"]
        assert writer._last_heartbeat_ok is False
        assert writer._heartbeat_running is False

    def test_a_table_size_sample_without_a_client_is_skipped(self, writer):
        writer.metrics = MagicMock()
        writer.ch_client = None
        writer._last_parts_sample_mono = -1e9

        writer._sample_table_parts_bytes()

        writer.metrics.clickhouse_table_parts_bytes.labels.assert_not_called()


class TestColumnarWrite:
    @pytest.mark.asyncio
    async def test_a_healthy_insert_goes_to_clickhouse_and_never_touches_the_wal(self, writer):
        await writer.write_columnar("ticks", COLUMNS, COLUMN_DATA, 2)

        writer.ch_client.insert.assert_called_once()
        assert writer.ch_client.insert.call_args.args[0] == "ticks"
        writer.wal.write.assert_not_awaited()
        assert writer.reconnects == []

    @pytest.mark.asyncio
    async def test_rows_sanitised_away_write_nothing_anywhere(self, writer):
        writer._sanitize_columnar = lambda table, names, data, count: ([], 0)

        await writer.write_columnar("ticks", COLUMNS, COLUMN_DATA, 2)

        writer.ch_client.insert.assert_not_called()
        writer.wal.write.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_insert_timeout_is_reported_and_the_rows_land_in_the_wal(self, writer):
        tracker = Tracker()
        writer._health_tracker = tracker
        writer.ch_client.insert.side_effect = socket.timeout("read timed out")

        await writer.write_columnar("ticks", COLUMNS, COLUMN_DATA, 2)

        assert writer.reconnects == ["insert_timeout"]
        assert [name for name, _ in tracker.events] == ["ch_timeout", "wal_fallback"]
        writer.wal.write.assert_awaited_once_with("ticks", ROWS)

    @pytest.mark.asyncio
    async def test_a_clickhouse_error_is_reported_and_the_rows_land_in_the_wal(self, writer):
        tracker = Tracker()
        writer._health_tracker = tracker
        writer.metrics = MagicMock()
        writer.ch_client.insert.side_effect = RuntimeError("code 241 memory limit")

        await writer.write_columnar("ticks", COLUMNS, COLUMN_DATA, 2)

        assert writer.reconnects == ["write_failed"]
        assert [name for name, _ in tracker.events] == ["ch_error", "wal_fallback"]
        writer.metrics.recorder_wal_writes_total.labels.assert_called_once_with(table="ticks")
        writer.wal.write.assert_awaited_once_with("ticks", ROWS)

    @pytest.mark.asyncio
    async def test_a_dropped_connection_schedules_a_reconnect_and_falls_back_to_the_wal(self, writer):
        writer.connected = False

        await writer.write_columnar("ticks", COLUMNS, COLUMN_DATA, 2)

        assert writer.reconnects == ["not_connected"]
        writer.ch_client.insert.assert_not_called()
        writer.wal.write.assert_awaited_once_with("ticks", ROWS)

    @pytest.mark.asyncio
    async def test_with_clickhouse_disabled_the_wal_takes_the_rows_without_a_reconnect(self, writer):
        writer.connected = False
        writer.ch_enabled = False

        await writer.write_columnar("ticks", COLUMNS, COLUMN_DATA, 2)

        assert writer.reconnects == []
        writer.wal.write.assert_awaited_once_with("ticks", ROWS)

    def test_a_columnar_insert_logs_start_and_success_when_asked_to(self, writer):
        writer._ch_insert_log_success = True
        writer._insert_warn_ms = 1e9

        with capture_logs() as logs:
            writer._ch_insert_columnar("ticks", COLUMNS, COLUMN_DATA, 2)

        assert [e["event"] for e in logs] == [
            "ClickHouse columnar insert start",
            "ClickHouse columnar insert success",
        ]
        assert [e["rows"] for e in logs] == [2, 2]

    def test_a_latency_gauge_that_raises_does_not_fail_a_columnar_insert(self, writer):
        writer.metrics = MagicMock()
        writer.metrics.recorder_ch_insert_latency_ms.labels.return_value.observe.side_effect = RuntimeError("closed")

        writer._ch_insert_columnar("ticks", COLUMNS, COLUMN_DATA, 2)

        writer.ch_client.insert.assert_called_once()

    def test_a_slow_columnar_insert_is_warned_about_with_its_mode(self, writer):
        writer._insert_warn_ms = -1.0

        with capture_logs() as logs:
            writer._ch_insert_columnar("ticks", COLUMNS, COLUMN_DATA, 2)

        assert [(e["event"], e["mode"]) for e in logs if e["log_level"] == "warning"] == [
            ("Slow ClickHouse insert", "columnar")
        ]


class TestRowWrite:
    @pytest.mark.asyncio
    async def test_an_insert_timeout_is_reported_and_the_rows_land_in_the_wal(self, writer):
        tracker = Tracker()
        writer._health_tracker = tracker
        writer.ch_client.insert.side_effect = socket.timeout("read timed out")

        await writer.write("ticks", list(ROWS))

        assert writer.reconnects == ["insert_timeout"]
        assert [name for name, _ in tracker.events] == ["ch_timeout", "wal_fallback"]
        writer.wal.write.assert_awaited_once_with("ticks", ROWS)

    @pytest.mark.asyncio
    async def test_a_clickhouse_error_is_reported_and_the_rows_land_in_the_wal(self, writer):
        tracker = Tracker()
        writer._health_tracker = tracker
        writer.ch_client.insert.side_effect = RuntimeError("code 999")

        await writer.write("ticks", list(ROWS))

        assert writer.reconnects == ["write_failed"]
        assert [name for name, _ in tracker.events] == ["ch_error", "wal_fallback"]

    @pytest.mark.asyncio
    async def test_a_double_fault_is_recorded_as_data_loss_and_raised(self, writer):
        tracker = Tracker()
        writer._health_tracker = tracker
        writer.connected = False
        writer.wal.write = AsyncMock(return_value=False)

        with pytest.raises(WriterDoubleFaultError, match="ticks"):
            await writer.write("ticks", list(ROWS))

        assert [name for name, _ in tracker.events] == ["wal_fallback", "data_loss"]
        assert tracker.events[-1][1] == {"table": "ticks", "count": 2}

    def test_a_row_insert_logs_start_and_success_when_asked_to(self, writer):
        writer._ch_insert_log_success = True
        writer._insert_warn_ms = 1e9

        with capture_logs() as logs:
            writer._ch_insert_once("ticks", list(ROWS))

        assert [e["event"] for e in logs] == ["ClickHouse row insert start", "ClickHouse row insert success"]

    def test_a_latency_gauge_that_raises_does_not_fail_a_row_insert(self, writer):
        writer.metrics = MagicMock()
        writer.metrics.recorder_ch_insert_latency_ms.labels.return_value.observe.side_effect = RuntimeError("closed")

        writer._ch_insert_once("ticks", list(ROWS))

        writer.ch_client.insert.assert_called_once()


class TestShutdownWalSync:
    @pytest.mark.asyncio
    async def test_an_incomplete_wal_directory_sync_is_reported(self, writer):
        writer.wal.sync_pending_directory = lambda: False

        with capture_logs() as logs:
            await writer.shutdown()

        assert "WAL directory sync incomplete on shutdown" in [e["event"] for e in logs]

    @pytest.mark.asyncio
    async def test_a_crashing_wal_directory_sync_is_reported_not_raised(self, writer):
        def boom() -> bool:
            raise OSError("fsync failed")

        writer.wal.sync_pending_directory = boom

        with capture_logs() as logs:
            await writer.shutdown()

        failed = [e for e in logs if e["event"] == "WAL directory sync failed on shutdown"]
        assert [e["error_type"] for e in failed] == ["OSError"]


class TestWithoutMetricsRegistry:
    @pytest.fixture
    def bare(self, writer) -> DataWriter:
        writer.metrics = None
        writer._health_tracker = None
        writer._max_retries = 1
        writer._init_schema = lambda: None
        writer._start_heartbeat_thread = lambda: None
        return writer

    def test_a_connect_without_metrics_still_connects(self, bare):
        bare.connected = False
        bare._create_clickhouse_client = lambda: MagicMock()

        bare.connect()

        assert bare.connected is True

    def test_a_failed_connect_without_metrics_stays_wal_only(self, bare):
        def refuse() -> Any:
            raise ConnectionError("refused")

        bare._create_clickhouse_client = refuse

        bare.connect()

        assert bare.connected is False

    @pytest.mark.asyncio
    async def test_an_async_connect_without_metrics_still_connects(self, bare):
        bare.connected = False
        bare._create_clickhouse_client = lambda: MagicMock()

        await bare.connect_async()

        assert bare.connected is True

    @pytest.mark.asyncio
    async def test_a_failed_async_connect_without_metrics_stays_wal_only(self, bare):
        def refuse() -> Any:
            raise ConnectionError("refused")

        bare._create_clickhouse_client = refuse

        await bare.connect_async()

        assert bare.connected is False

    def test_schema_init_without_metrics_marks_the_schema_ready(self, tmp_path, env, monkeypatch):
        w = DataWriter(wal_dir=str(tmp_path))
        w.metrics = None
        monkeypatch.setattr(writer_mod, "apply_schema", lambda client: None)

        w._init_schema()

        assert w._schema_initialized is True

    def test_a_failed_heartbeat_without_metrics_still_schedules_the_reconnect(self, bare, monkeypatch):
        bare.ch_enabled = True
        bare.ch_client.command.side_effect = ConnectionError("gone")
        monkeypatch.setattr(writer_mod, "time", sleepless_time())
        monkeypatch.setattr(writer_mod, "threading", patched_module(threading, Thread=ImmediateThread))
        bare._heartbeat_running = False

        writer_mod.DataWriter._start_heartbeat_thread(bare)

        assert bare.reconnects == ["heartbeat_failed"]

    @pytest.mark.asyncio
    async def test_a_columnar_timeout_without_a_health_tracker_still_reaches_the_wal(self, bare):
        bare.ch_client.insert.side_effect = socket.timeout("read timed out")

        await bare.write_columnar("ticks", COLUMNS, COLUMN_DATA, 2)

        assert bare.reconnects == ["insert_timeout"]
        bare.wal.write.assert_awaited_once_with("ticks", ROWS)

    def test_inserts_without_metrics_do_not_observe_latency(self, bare):
        bare._ch_insert_columnar("ticks", COLUMNS, COLUMN_DATA, 2)
        bare._ch_insert_once("ticks", list(ROWS))

        assert bare.ch_client.insert.call_count == 2
